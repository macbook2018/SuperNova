"""Read-only v4.29.4 data API for explicitly registered tenant-dedicated instances."""

import json
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Query
from sqlalchemy import select

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.billing.credentials import resolve_platform_api_key
from app.core.config import get_settings
from app.inbox.service import error
from app.models.bot_runtime import BotInstance

router = APIRouter(prefix="/inbox/astrbot", tags=["对话记录"])
MAX_RESPONSE = 8 * 1024 * 1024


def connections():
    settings = get_settings()
    try:
        entries = json.loads(settings.inbox_astrbot_sources_json or "{}")
        unique = set()
        result = {}
        for instance_id, entry in entries.items():
            url = entry["url"].rstrip("/")
            parts = urlsplit(url)
            loopback = settings.environment == "development" and parts.hostname in {
                "127.0.0.1",
                "::1",
                "localhost",
            }
            if (
                parts.scheme != "https"
                and not (loopback and parts.scheme == "http")
                or not parts.hostname
                or parts.username
                or parts.password
                or parts.query
                or parts.fragment
                or url.lower() in unique
                or not entry["credential_ref"]
            ):
                raise ValueError
            unique.add(url.lower())
            result[UUID(instance_id)] = (UUID(entry["tenant_id"]), url, entry["credential_ref"])
        return result
    except (AttributeError, TypeError, KeyError, ValueError):
        raise error(503, "astrbot_configuration", "AstrBot 只读来源配置无效") from None


def connection(db, tenant_id, instance_id):
    entry = connections().get(instance_id)
    bot = db.scalar(
        select(BotInstance.id).where(
            BotInstance.tenant_id == tenant_id, BotInstance.id == instance_id
        )
    )
    if not bot or not entry or entry[0] != tenant_id:
        raise error(404, "astrbot_not_found", "未授权此实例的持久历史")
    return entry[1], resolve_platform_api_key(entry[2])


def remote(endpoint, path, **params):
    base, secret = endpoint
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            with client.stream(
                "GET",
                base + "/api/v1/conversations" + path,
                params=params,
                headers={"X-API-Key": secret},
            ) as response:
                response.raise_for_status()
                buf = bytearray()
                for chunk in response.iter_bytes():
                    if len(buf) + len(chunk) > MAX_RESPONSE:
                        raise ValueError
                    buf.extend(chunk)
        body = json.loads(buf)
        if body.get("status") != "ok" or not isinstance(body.get("data"), dict):
            raise ValueError
        return body["data"]
    except (httpx.HTTPError, ValueError, AttributeError):
        raise error(
            502, "astrbot_data_unavailable", "无法读取实例历史，请检查实例及 data 权限"
        ) from None


@router.get("/instances")
def instances(principal: CurrentPrincipal, db: DatabaseSession):
    tid = principal.tenant.id
    allowed = [iid for iid, entry in connections().items() if entry[0] == tid]
    rows = db.execute(
        select(BotInstance.id, BotInstance.name)
        .where(BotInstance.tenant_id == tid, BotInstance.id.in_(allowed))
        .order_by(BotInstance.name)
    ).all()
    return [{"id": iid, "name": name} for iid, name in rows]


def summary(item):
    return {key: item.get(key) for key in ("cid", "user_id", "title", "updated_at", "platform_id")}


@router.get("/{instance_id}/conversations")
def conversations(
    instance_id: UUID,
    principal: CurrentPrincipal,
    db: DatabaseSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    keyword: str = Query("", max_length=200),
):
    endpoint = connection(db, principal.tenant.id, instance_id)
    data = remote(
        endpoint,
        "",
        page=page,
        page_size=page_size,
        search=keyword,
        include_history="false",
        sort_by="updated_at",
    )
    return {
        "items": [summary(v) for v in data["conversations"]],
        "total": data["pagination"]["total"],
    }


@router.get("/{instance_id}/history")
def history(
    instance_id: UUID,
    principal: CurrentPrincipal,
    db: DatabaseSession,
    cid: str = Query(min_length=1, max_length=256),
    user_id: str = Query(min_length=1, max_length=512),
):
    endpoint = connection(db, principal.tenant.id, instance_id)
    if any(segment in {".", "..", ""} for segment in cid.split("/")):
        raise error(422, "invalid_conversation_id", "会话 ID 无效")
    listing = remote(endpoint, "", search=cid, umo=user_id, include_history="false", page_size=100)
    if not any(
        (row.get("cid"), row.get("user_id")) == (cid, user_id)
        for row in listing.get("conversations", [])
    ):
        raise error(404, "astrbot_conversation_not_found", "该实例下未找到对应会话")
    data = remote(endpoint, "/" + quote(cid, safe=""), user_id=user_id)
    if (data.get("cid"), data.get("user_id")) != (cid, user_id):
        raise error(404, "astrbot_identity_mismatch", "返回的会话归属不匹配")
    items = data.get("history") or []
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            raise error(502, "astrbot_invalid_history", "远端会话历史格式错误") from None
    if not isinstance(items, list):
        raise error(502, "astrbot_invalid_history", "远端会话历史格式错误")
    messages = []
    for item in items:
        if not isinstance(item, dict) or item.get("role") not in {"user", "assistant"}:
            continue
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(
                v["text"]
                for v in content
                if isinstance(v, dict)
                and v.get("type") == "text"
                and isinstance(v.get("text"), str)
            )
        if isinstance(content, str) and content:
            messages.append({"role": item["role"], "text": content, "sender": item.get("name")})
    return {"items": messages, "total": len(messages)}
