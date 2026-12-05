import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import Field, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.api import inbox
from app.api.api_keys import _create_record
from app.api.deps import CurrentPrincipal, DatabaseSession
from app.core.config import get_settings
from app.core.secret_encryption import decrypt_provider_api_key, encrypt_provider_api_key
from app.core.security import hash_secret
from app.inbox.service import (
    Source,
    append_message,
    change_state,
    error,
    find_conversation,
    open_conversation,
    recording_policy,
    turn_open,
)
from app.models.catalog import Persona
from app.models.identity import Tenant
from app.models.inbox import Conversation, ConversationMessage, InboxSource
from app.models.web_site import WebSite, WebVisitorMigration
from app.web_chat.limits import limit

router = APIRouter(tags=["网页客服"])
ASSETS = Path(__file__).parent / "assets"
HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


class SiteInput(inbox.Input):
    name: str = Field(min_length=1, max_length=80)
    persona_id: UUID
    origins: list[str] = Field(max_length=32)

    @field_validator("origins")
    @classmethod
    def exact_origins(cls, values):
        result = []
        for value in values:
            raw = value.strip()
            u = urlsplit(raw if "://" in raw else "https://" + raw)
            host = (u.hostname or "").encode("idna").decode().lower()
            if (
                not HOST.fullmatch(host)
                or u.path not in ("", "/")
                or u.query
                or u.fragment
                or u.username is not None
                or u.password is not None
                or u.scheme not in ("https", "http")
            ):
                raise ValueError("请填写完整网站来源，例如 https://www.example.com")
            port = u.port
            origin = f"{u.scheme}://{host}"
            if port is not None and port != (443 if u.scheme == "https" else 80):
                origin += f":{port}"
            result.append(origin)
        return list(dict.fromkeys(result))


def site_view(site):
    return {k: getattr(site, k) for k in ("id", "name", "persona_id", "origins")}


def check_persona(db, tid, pid):
    persona = db.scalar(select(Persona).where(Persona.tenant_id == tid, Persona.id == pid))
    if not persona or not persona.enabled:
        raise error(422, "invalid_site_persona", "请选择本工作空间已启用的 AI 助手")
    return persona


@router.get("/web-sites")
def sites(principal: CurrentPrincipal, db: DatabaseSession):
    rows = db.scalars(
        select(WebSite)
        .where(WebSite.tenant_id == principal.tenant.id)
        .order_by(WebSite.name, WebSite.id)
    )
    return [site_view(row) for row in rows]


@router.post("/web-sites", status_code=201)
def create_site(body: SiteInput, principal: CurrentPrincipal, db: DatabaseSession):
    inbox.owner(principal)
    tid, sid = principal.tenant.id, uuid4()
    check_persona(db, tid, body.persona_id)
    secret = "sn_inbox_" + secrets.token_urlsafe(32)
    source = InboxSource(
        tenant_id=tid, platform="web", source_id=sid, name=body.name, token_hash=hash_secret(secret)
    )
    key, gateway = _create_record(principal, "网页客服 · " + body.name[:48], None)
    site = WebSite(
        id=sid,
        tenant_id=tid,
        **body.model_dump(),
        source_secret=encrypt_provider_api_key(secret),
        gateway_secret=encrypt_provider_api_key(gateway),
    )
    db.add_all([key, source, site])
    db.commit()
    return site_view(site)


@router.put("/web-sites/{sid}")
def edit_site(sid: UUID, body: SiteInput, principal: CurrentPrincipal, db: DatabaseSession):
    inbox.owner(principal)
    site = db.scalar(
        select(WebSite)
        .where(WebSite.id == sid, WebSite.tenant_id == principal.tenant.id)
        .with_for_update()
    )
    if not site:
        raise error(404, "site_not_found", "站点不存在")
    check_persona(db, site.tenant_id, body.persona_id)
    site.name, site.persona_id, site.origins = body.name, body.persona_id, body.origins
    db.get(InboxSource, (site.tenant_id, "web", site.id)).name = body.name
    db.commit()
    return site_view(site)


def public_site(sid: UUID, db: DatabaseSession):
    site = db.scalar(
        select(WebSite).join(Tenant).where(WebSite.id == sid, Tenant.status == "active")
    )
    if not site:
        raise error(404, "site_not_found", "此站点不可用")
    return site


Site = Annotated[WebSite, Depends(public_site)]


@router.get("/web-chat/{sid}/")
def window(site: Site):
    limit(site.id, "page")
    frames = " ".join(site.origins) or "'none'"
    return FileResponse(
        ASSETS / "chat.html",
        headers={
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
            f"connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors {frames}",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/web-assets/{filename}")
def asset(filename: str):
    if filename not in {"chat.js", "chat.css", "widget.js"}:
        raise error(404, "asset_not_found", "资源不存在")
    return FileResponse(ASSETS / filename)


ACCESS_TTL = timedelta(minutes=15)
RESUME_TTL = timedelta(days=7)
RESUME_COOKIE = "sn_web_resume"


def visitor_claims(token: str, audience: str, site: WebSite):
    try:
        claims = jwt.decode(
            token,
            get_settings().jwt_secret,
            algorithms=["HS256"],
            audience=audience,
            issuer="supernova",
            options={"require": ["exp", "sid", "sub", "cid"]},
        )
        if UUID(claims["sid"]) != site.id:
            raise ValueError
        return str(UUID(claims["sub"])), str(UUID(claims["cid"])), claims["exp"]
    except (jwt.InvalidTokenError, ValueError, KeyError, TypeError):
        raise error(401, "invalid_visitor", "访客凭证已失效") from None


def signed_visitor(site, visitor_id, conversation_id, audience, expires):
    return jwt.encode(
        {
            "iss": "supernova",
            "aud": audience,
            "sid": str(site.id),
            "sub": visitor_id,
            "cid": conversation_id,
            "exp": expires,
        },
        get_settings().jwt_secret,
        algorithm="HS256",
    )


def migration_deadline(db, site_id, vid, cid, expiry, now):
    # Concurrent tabs and later API processes must see the first deadline.
    identity_hash = hash_secret(f"{vid}:{cid}")
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(
        insert(WebVisitorMigration)
        .values(
            site_id=site_id,
            identity_hash=identity_hash,
            resume_until=min(expiry, int((now + RESUME_TTL).timestamp())),
        )
        .on_conflict_do_nothing(index_elements=["site_id", "identity_hash"])
    )
    deadline = db.get(WebVisitorMigration, (site_id, identity_hash)).resume_until
    db.commit()
    if now.timestamp() >= deadline:
        raise error(401, "invalid_visitor", "旧版会话续接期已结束")
    return datetime.fromtimestamp(min(expiry, deadline), UTC)


@router.post("/web-chat/{sid}/session")
def session(site: Site, db: DatabaseSession, request: Request, response: Response):
    limit(site.id, "session")
    policy = recording_policy(db, site.tenant_id)
    if not policy or not policy.enabled:
        raise error(409, "recording_disabled", "此站点尚未开放咨询")

    mode = request.headers.get("x-web-session")
    now = datetime.now(UTC)
    resume_expires = now + RESUME_TTL
    legacy = request.headers.get("authorization", "").removeprefix("Bearer ")
    pending_matches = False
    if mode == "resume":
        vid, cid, expiry = visitor_claims(
            request.cookies.get(RESUME_COOKIE, ""), "web-resume", site
        )
        resume_expires = datetime.fromtimestamp(expiry, UTC)
        if legacy:
            # A second tab can still have the old pending format after the first
            # tab removed the shared legacy token from localStorage.
            try:
                old_vid, old_cid, _ = visitor_claims(legacy, "web-visitor", site)
                pending_matches = (old_vid, old_cid) == (vid, cid)
            except HTTPException:
                pending_matches = False
    elif mode == "migrate":
        # Accept the pre-split credential only at this exchange endpoint.
        vid, cid, expiry = visitor_claims(legacy, "web-visitor", site)
        resume_expires = migration_deadline(db, site.id, vid, cid, expiry, now)
    elif mode in (None, "start"):
        vid, cid = str(uuid4()), str(uuid4())
    else:
        raise error(400, "invalid_web_session", "未知的访客会话操作")

    # A custom header requires a preflight on cross-origin browser requests.
    if mode in ("start", "migrate"):
        resume = signed_visitor(site, vid, cid, "web-resume", resume_expires)
        max_age = int((resume_expires - now).total_seconds())
        # Python 3.12 SimpleCookie does not support the Partitioned attribute.
        response.headers.append(
            "Set-Cookie",
            f"{RESUME_COOKIE}={resume}; Path=/web-chat/{site.id}/session; Max-Age={max_age}; "
            "Secure; HttpOnly; SameSite=None; Partitioned",
        )
    response.headers["Cache-Control"] = "no-store"
    access = signed_visitor(site, vid, cid, "web-access", min(now + ACCESS_TTL, resume_expires))
    return {"token": access, "conversation_id": cid, "legacy_pending_matches": pending_matches}


@dataclass(frozen=True)
class Visitor:
    site: WebSite
    source: Source
    visitor_id: str
    external_id: str


def visitor(site: Site, db: DatabaseSession, authorization: Annotated[str, Header()] = ""):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        raise error(401, "invalid_visitor", "访客凭证已失效")
    vid, cid, _ = visitor_claims(token, "web-access", site)
    source = inbox.get_source(db, "Bearer " + decrypt_provider_api_key(site.source_secret))
    if (source.tenant_id, source.source_id) != (site.tenant_id, site.id):
        raise error(403, "invalid_site_source", "站点来源不可用")
    return Visitor(site, source, vid, cid)


Guest = Annotated[Visitor, Depends(visitor)]


class TextInput(inbox.Input):
    event_id: UUID
    text: str = Field(min_length=1, max_length=4000, pattern=r"\S")


@router.get("/web-chat/{sid}/history")
def history(guest: Guest, db: DatabaseSession, page: Annotated[int, Query(ge=1)] = 1):
    limit(guest.site.id, "history", guest.visitor_id)
    conv = db.scalar(
        select(Conversation).where(
            *guest.source.scope(), Conversation.external_id == guest.external_id
        )
    )
    items, state, total = [], "open", 0
    if conv:
        state = conv.state
        data = inbox.channel_history(conv.id, guest.source, db, guest.external_id, page, 50)
        total = data["total"]
        items = [
            {k: row[k] for k in ("id", "role", "text", "seq", "created_at")}
            for row in data["items"]
        ]
    return {"name": guest.site.name, "state": state, "items": items, "total": total}


@router.post("/web-chat/{sid}/handoff")
def request_human(guest: Guest, db: DatabaseSession):
    limit(guest.site.id, "send", guest.visitor_id)
    policy = recording_policy(db, guest.site.tenant_id)
    if not policy or not policy.enabled:
        raise error(409, "recording_disabled", "此站点暂未开放咨询")
    conv = open_conversation(db, guest.source, guest.external_id, "private")
    if not conv.last_seq:
        append_message(
            db,
            conv,
            role="customer",
            text="请求人工客服",
            sender_id=guest.visitor_id,
            sender_name="访客 " + guest.visitor_id[:6],
            event_id="initial-handoff",
        )
    return inbox.handoff(conv.id, guest.source, db)


@router.post("/web-chat/{sid}/messages")
def send(body: TextInput, guest: Guest, db: DatabaseSession):
    limit(guest.site.id, "send", guest.visitor_id)
    source = guest.source
    inbound = inbox.write_message(
        inbox.MessageInput(
            external_id=guest.external_id,
            kind="private",
            role="customer",
            sender_id=guest.visitor_id,
            sender_name="访客 " + guest.visitor_id[:6],
            text=body.text,
            event_id=str(body.event_id),
        ),
        source,
        db,
    )
    conv, msg = inbox.live_message(db, source, inbound["id"])
    if not turn_open(conv, msg):
        return {"state": conv.state}
    # A lost HTTP response can be retried after an owner changes the bound assistant
    # or the subscription ends. Deliver the original answer without another generation.
    prior = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id,
            ConversationMessage.reply_to == msg.id,
            ConversationMessage.role == "assistant",
            ConversationMessage.event_id == "web-" + msg.id.hex,
        )
    )
    if prior:
        if prior.delivery == "pending":
            inbox.release(prior.id, source, db)
        return {"state": conv.state}
    try:
        persona = check_persona(db, source.tenant_id, guest.site.persona_id)
        reply = inbox.generate(
            msg.id,
            inbox.GenerateInput(model=persona.slug),
            source,
            db,
            decrypt_provider_api_key(guest.site.gateway_secret),
        )
        inbox.release(reply["id"], source, db)
    except HTTPException as exc:
        db.rollback()
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        if code == "idempotency_in_progress":
            raise error(409, code, "正在生成回复") from None
        conv, msg = inbox.live_message(db, source, inbound["id"])
        if turn_open(conv, msg):
            change_state(db, conv, "handoff")
            db.commit()
        return {"state": conv.state}
    return {"state": "open"}


@router.post("/web-sites/conversations/{cid}/reply")
def human_reply(cid: UUID, body: TextInput, principal: CurrentPrincipal, db: DatabaseSession):
    recording_policy(db, principal.tenant.id)
    conv = find_conversation(db, principal.tenant.id, cid, lock=True)
    if conv.platform != "web" or conv.state != "human" or conv.assignee_id != principal.user.id:
        raise error(403, "assignee_required", "请先接手该网页会话")
    site = db.get(WebSite, conv.source_id)
    if not site or site.tenant_id != principal.tenant.id:
        raise error(404, "site_not_found", "站点不存在")
    source = inbox.get_source(db, "Bearer " + decrypt_provider_api_key(site.source_secret))
    message = inbox.MessageInput(
        external_id=conv.external_id,
        kind="private",
        role="human",
        text=body.text,
        event_id=str(body.event_id),
        sender_id=str(principal.user.id),
        sender_name=principal.user.display_name,
    )
    return inbox.write_message(message, source, db)
