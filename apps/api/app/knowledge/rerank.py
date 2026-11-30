"""One independently authorized and metered reranker call per retrieval."""

import asyncio
import json
import math
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import anyio
import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from structlog.contextvars import get_contextvars

from app.billing.credentials import resolve_platform_api_key
from app.core.config import get_settings
from app.core.secret_encryption import decrypt_provider_api_key
from app.knowledge.network import validate_public_service_url
from app.models.catalog import ModelProvider
from app.models.rerank import PersonaRerankConfig, PersonaRerankGrant, RerankAttempt

CANDIDATE_LIMIT = 20
PROBE_QUERY = "哪个城市是法国首都？"
PROBE_DOCUMENTS = ["东京是日本首都。", "巴黎是法国首都。"]


def endpoint_for(base_url):
    base = base_url.strip().rstrip("/")
    parts = urlsplit(base)
    settings = get_settings()
    local = settings.environment.lower() not in {"prod", "production"} and parts.hostname in {
        "127.0.0.1",
        "localhost",
        "::1",
    }
    allowed = {h.strip().lower() for h in settings.rerank_allowed_hosts.split(",")}
    if (
        not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or (
            not local
            and (
                parts.scheme != "https"
                or parts.hostname not in allowed
                or parts.port not in (None, 443)
            )
        )
        or (local and parts.scheme not in {"http", "https"})
    ):
        raise ValueError("rerank_endpoint_unavailable")
    if parts.path.endswith("/rerank"):
        return base
    return base + ("/rerank" if parts.path.endswith("/v1") else "/v1/rerank")


@dataclass(frozen=True)
class Route:
    source: str
    provider_id: UUID | None
    endpoint: str
    model: str
    timeout_ms: int
    credential_ref: str | None = field(repr=False)
    key: str = field(repr=False)


def platform_option():
    settings = get_settings()
    if not all((settings.rerank_base_url, settings.rerank_model, settings.rerank_credential_ref)):
        return None
    try:
        endpoint = endpoint_for(settings.rerank_base_url)
        resolve_platform_api_key(settings.rerank_credential_ref)
    except (HTTPException, ValueError):
        return None
    return {"endpoint": endpoint, "model": settings.rerank_model}


def resolve_route(db, tenant_id, spec):
    credential_ref = None
    if spec.source == "platform":
        settings = get_settings()
        if (
            spec.provider_id is not None
            or not settings.rerank_base_url
            or spec.model != settings.rerank_model
            or not settings.rerank_credential_ref
        ):
            raise ValueError("rerank_platform_unavailable")
        base_url = settings.rerank_base_url
        credential_ref = settings.rerank_credential_ref
        try:
            key = resolve_platform_api_key(credential_ref)
        except HTTPException:
            raise ValueError("rerank_credential_unavailable") from None
    else:
        provider = db.scalar(
            select(ModelProvider)
            .where(
                ModelProvider.id == spec.provider_id,
                ModelProvider.tenant_id == tenant_id,
                ModelProvider.enabled.is_(True),
                ModelProvider.provider_type != "anthropic",
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if provider is None or not provider.api_key_ciphertext:
            raise ValueError("rerank_provider_unavailable")
        base_url = provider.base_url
        try:
            key = decrypt_provider_api_key(provider.api_key_ciphertext)
        except (ValueError, RuntimeError):
            raise ValueError("rerank_credential_unavailable") from None
    endpoint = endpoint_for(base_url)
    if endpoint != spec.endpoint or not key:
        raise ValueError("rerank_destination_changed")
    return Route(
        spec.source, spec.provider_id, endpoint, spec.model, spec.timeout_ms, credential_ref, key
    )


def grant_ids(db, tenant_id, persona_id):
    return set(
        db.scalars(
            select(PersonaRerankGrant.knowledge_base_id).where(
                PersonaRerankGrant.tenant_id == tenant_id,
                PersonaRerankGrant.persona_id == persona_id,
            )
        )
    )


def authorized_route(db, tenant_id, persona_id, revision, kb_ids):
    policy = db.get(
        PersonaRerankConfig,
        (tenant_id, persona_id),
        populate_existing=True,
        with_for_update={"read": True},
    )
    if not policy or policy.revision != revision:
        return None, "configuration_changed"
    if not kb_ids.issubset(grant_ids(db, tenant_id, persona_id)):
        return None, "scope_unapproved"
    try:
        route = resolve_route(db, tenant_id, policy)
    except ValueError:
        return None, "provider_unavailable"
    if route.credential_ref != policy.credential_ref:
        return None, "configuration_changed"
    return route, None


@dataclass(frozen=True)
class Outcome:
    status: str
    scores: tuple[float, ...] = ()
    input_tokens: int | None = None
    output_tokens: int | None = None


def _tokens(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def parse_response(data, count):
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("invalid_response")
    scores = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_response")
        index, score = row.get("index"), row.get("relevance_score")
        if (
            type(index) is not int
            or not 0 <= index < count
            or index in scores
            or type(score) not in (int, float)
            or not math.isfinite(score)
        ):
            raise ValueError("invalid_response")
        scores[index] = float(score)
    meta = data.get("meta")
    tokens = meta.get("tokens") if isinstance(meta, dict) else None
    tokens = tokens if isinstance(tokens, dict) else {}
    return Outcome(
        "succeeded",
        tuple(scores[i] for i in range(count)),
        _tokens(tokens.get("input_tokens")),
        _tokens(tokens.get("output_tokens")),
    )


async def _post(route, query, documents):
    async with asyncio.timeout(route.timeout_ms / 1000):
        await anyio.to_thread.run_sync(
            validate_public_service_url, route.endpoint, abandon_on_cancel=True
        )
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=route.timeout_ms / 1000
        ) as client:
            async with client.stream(
                "POST",
                route.endpoint,
                headers={"Authorization": "Bearer " + route.key, "Accept-Encoding": "identity"},
                json={
                    "model": route.model,
                    "query": query[:4000],
                    "documents": [s[:3000] for s in documents],
                    "top_n": len(documents),
                    "return_documents": False,
                },
            ) as response:
                if response.status_code in (401, 403):
                    return Outcome("permission_denied")
                if response.status_code == 429:
                    return Outcome("rate_limited")
                if response.status_code != 200:
                    return Outcome("provider_error")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    return Outcome("invalid_response")
                body = bytearray()
                async for part in response.aiter_raw():
                    if len(body) + len(part) > 64 * 1024:
                        return Outcome("invalid_response")
                    body.extend(part)
                return parse_response(json.loads(body), len(documents))


def start_attempt(db, tenant_id, persona_id, route, operation, count):
    attempt_id = uuid4()
    db.add(
        RerankAttempt(
            id=attempt_id,
            tenant_id=tenant_id,
            persona_id=persona_id,
            request_id=get_contextvars().get("request_id"),
            operation=operation,
            source=route.source,
            model=route.model,
            status="started",
            candidate_count=count,
        )
    )
    return attempt_id


def finish_attempt(db, attempt_id, route, query, documents):
    # The caller committed the intent and released its permission/snapshot locks before HTTP.
    started = time.monotonic()
    try:
        outcome = asyncio.run(_post(route, query, documents))
    except (TimeoutError, httpx.TimeoutException):
        outcome = Outcome("timeout")
    except httpx.RequestError:
        outcome = Outcome("provider_error")
    except (ValueError, OverflowError, RecursionError):
        outcome = Outcome("invalid_response")
    elapsed = round((time.monotonic() - started) * 1000)
    db.execute(
        update(RerankAttempt)
        .where(RerankAttempt.id == attempt_id)
        .values(
            status=outcome.status,
            latency_ms=elapsed,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
        )
    )
    db.commit()
    return outcome, elapsed
