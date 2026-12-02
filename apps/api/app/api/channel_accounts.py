from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.api_keys import _create_record
from app.api.deps import CurrentPrincipal, DatabaseSession, Principal
from app.audio.configuration import missing_audio_configuration
from app.core.config import get_settings
from app.models.catalog import Persona
from app.models.channel import ChannelAccount
from app.models.identity import ApiKey
from app.models.wecom_kf import WeComBinding, WeComWake
from app.schemas.channel import ChannelCreate, ChannelRead, ChannelUpdate

router = APIRouter(prefix="/channel-accounts", tags=["渠道账号"])


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _require_owner(principal: Principal) -> None:
    if principal.membership.role != "owner":
        raise _error(403, "channel_owner_required", "需要工作空间所有者权限")


def _account(
    db: Session, tenant_id: UUID, account_id: UUID, *, lock: bool = True
) -> ChannelAccount:
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == tenant_id,
        ChannelAccount.id == account_id,
    )
    account = db.scalar(query.with_for_update() if lock else query)
    if account is None:
        raise _error(404, "channel_not_found", "渠道账号不存在")
    return account


def _persona(db: Session, tenant_id: UUID, persona_id: UUID) -> Persona:
    persona = db.scalar(
        select(Persona).where(
            Persona.tenant_id == tenant_id,
            Persona.id == persona_id,
        )
    )
    if persona is None:
        raise _error(404, "persona_not_found", "人格不存在")
    if not persona.enabled:
        raise _error(409, "persona_disabled", "请先启用绑定的人格")
    return persona


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


def _usable(key: ApiKey) -> bool:
    expiry = _utc(key.expires_at)
    return key.status == "active" and (expiry is None or expiry > datetime.now(UTC))


def _owned_key(db: Session, principal: Principal, key_id: UUID | None) -> ApiKey:
    if key_id is None:
        raise _error(422, "channel_key_required", "请选择这个账号专用的 SuperNova API Key")
    key = db.scalar(
        select(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.user_id == principal.user.id,
            ApiKey.tenant_id == principal.tenant.id,
        )
        .with_for_update()
    )
    if key is None:
        raise _error(404, "api_key_not_found", "API 密钥不存在")
    if not _usable(key):
        raise _error(409, "api_key_not_active", "请选择仍在有效期内的 API Key")
    return key


def _validate_route(platform: str, mode: str, group_rules: dict) -> None:
    if (platform == "wecom_kf") != (mode == "official"):
        raise _error(422, "channel_mode_invalid", "所选渠道与接入模式不匹配")
    if platform == "wecom_kf" and group_rules:
        raise _error(422, "channel_groups_unsupported", "微信客服仅支持客户单聊")


def _commit_binding(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _error(
            409, "channel_binding_conflict", "登录账号或专用密钥已绑定，请刷新后核对"
        ) from None


def _read(
    account: ChannelAccount,
    persona: Persona,
    key: ApiKey,
    principal: Principal,
    audio_missing: list[str],
) -> ChannelRead:
    error = account.last_error_code
    error_time = account.last_error_at
    if account.mode == "astrbot":
        status, error, error_time = "unavailable", "astrbot_adapter_unavailable", None
    elif not account.enabled:
        status = "stopped"
    elif not _usable(key):
        status, error, error_time = "error", "api_key_not_active", None
    elif not persona.enabled:
        status, error, error_time = "error", "persona_disabled", None
    else:
        # Connection health only uses signals from the current activation.
        since = _utc(account.started_at) or datetime.min.replace(tzinfo=UTC)
        success = _utc(account.last_success_at)
        failure = _utc(account.last_error_at)
        if error and failure and failure >= since and (not success or failure >= success):
            status = "error"
        elif success and success >= since:
            status = "connected"
        else:
            status = "waiting"
    return ChannelRead(
        id=account.id,
        name=account.name,
        platform=account.platform,
        mode=account.mode,
        account_wxid=account.account_wxid,
        source_account_id=account.source_account_id,
        persona_id=account.persona_id,
        persona_slug=persona.slug,
        api_key_id=key.id,
        enabled=account.enabled,
        status=status,
        last_error_code=error,
        last_error_at=error_time,
        last_activity_at=account.last_activity_at,
        received_count=account.received_count,
        sent_count=account.sent_count,
        failed_count=account.failed_count,
        private_enabled=account.private_enabled,
        prevent_self_reply=account.prevent_self_reply,
        group_rules=account.group_rules,
        can_manage=principal.membership.role == "owner",
        audio_missing=audio_missing if account.platform == "wechat" else [],
    )


def _response(db: Session, account: ChannelAccount, principal: Principal) -> ChannelRead:
    return _read(
        account,
        db.get(Persona, account.persona_id),
        db.get(ApiKey, account.api_key_id),
        principal,
        missing_audio_configuration(get_settings()),
    )


@router.get("", response_model=list[ChannelRead])
def list_accounts(principal: CurrentPrincipal, db: DatabaseSession):
    rows = db.execute(
        select(ChannelAccount, Persona, ApiKey)
        .join(Persona, Persona.id == ChannelAccount.persona_id)
        .join(ApiKey, ApiKey.id == ChannelAccount.api_key_id)
        .where(ChannelAccount.tenant_id == principal.tenant.id)
        .order_by(ChannelAccount.created_at.desc(), ChannelAccount.id)
    )
    audio_missing = missing_audio_configuration(get_settings())
    return [
        _read(account, persona, key, principal, audio_missing) for account, persona, key in rows
    ]


@router.get("/{account_id}", response_model=ChannelRead)
def get_account(account_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    account = _account(db, principal.tenant.id, account_id, lock=False)
    return _response(db, account, principal)


@router.post("", response_model=ChannelRead, status_code=201)
def create_account(payload: ChannelCreate, principal: CurrentPrincipal, db: DatabaseSession):
    _require_owner(principal)
    _validate_route(payload.platform, payload.mode, payload.group_rules)
    if payload.account_wxid.endswith("@chatroom"):
        raise _error(422, "channel_login_required", "请填写登录账号，群 ID 应填入群规则")
    _persona(db, principal.tenant.id, payload.persona_id)
    if payload.platform == "wecom_kf":
        if payload.api_key_id is not None:
            raise _error(422, "official_key_is_managed", "微信客服使用系统管理的渠道密钥")
        key, _ = _create_record(principal, f"微信客服 {payload.name}"[:80], None)
        db.add(key)
        db.flush()
    else:
        key = _owned_key(db, principal, payload.api_key_id)
    account = ChannelAccount(
        tenant_id=principal.tenant.id,
        api_key_id=key.id,
        **payload.model_dump(exclude={"api_key_id"}),
    )
    db.add(account)
    _commit_binding(db)
    return _response(db, account, principal)


@router.patch("/{account_id}", response_model=ChannelRead)
def update_account(
    account_id: UUID, payload: ChannelUpdate, principal: CurrentPrincipal, db: DatabaseSession
):
    _require_owner(principal)
    binding_key = None
    if payload.api_key_id is not None:
        # Rotation and revocation lock the key before its binding. Keep that order,
        # including simultaneous replacements, and reject a stale binding.
        binding_key = db.scalar(
            select(ChannelAccount.api_key_id).where(
                ChannelAccount.tenant_id == principal.tenant.id, ChannelAccount.id == account_id
            )
        )
        if binding_key is None:
            raise _error(404, "channel_not_found", "渠道账号不存在")
        db.scalars(
            select(ApiKey.id)
            .where(
                ApiKey.tenant_id == principal.tenant.id,
                ApiKey.id.in_((binding_key, payload.api_key_id)),
            )
            .order_by(ApiKey.id)
            .with_for_update()
        ).all()
    account = _account(db, principal.tenant.id, account_id)
    if binding_key is not None and account.api_key_id != binding_key:
        raise _error(409, "channel_binding_changed", "专用密钥已更改，请刷新后重试")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise _error(422, "channel_empty_update", "请选择需要修改的设置")
    if account.enabled and {"mode", "persona_id", "api_key_id"} & changes.keys():
        raise _error(409, "channel_stop_first", "请先停止渠道，再修改模式、人格或密钥")
    _validate_route(
        account.platform,
        changes.get("mode", account.mode),
        changes.get("group_rules", account.group_rules),
    )
    if "persona_id" in changes:
        _persona(db, principal.tenant.id, changes["persona_id"])
    if "api_key_id" in changes:
        if account.platform != "wechat":
            raise _error(422, "official_key_is_managed", "微信客服使用系统管理的渠道密钥")
        key = _owned_key(db, principal, changes["api_key_id"])
        if key.id != account.api_key_id:
            previous = db.get(ApiKey, account.api_key_id)
            previous.status = "revoked"
            previous.revoked_at = datetime.now(UTC)
    for name, value in changes.items():
        setattr(account, name, value)
    _commit_binding(db)
    return _response(db, account, principal)


def _start_check(db: Session, account: ChannelAccount):
    if account.platform == "wecom_kf":
        binding = db.get(WeComBinding, account.id)
        if binding is None:
            raise _error(
                409,
                "wecom_credentials_missing",
                "请先保存企业 ID、自建应用 Secret、Token 和 EncodingAESKey",
            )
        from app.api.wecom_kf import verified_binding

        if verified_binding(db, account, binding, lock=True) is None:
            raise _error(
                409, "wecom_callback_unverified", "请先在企业微信后台保存回调 URL 并通过验证"
            )
    if account.mode == "astrbot":
        raise _error(409, "astrbot_adapter_unavailable", "当前部署尚未接入 AstrBot 微信适配器")
    _persona(db, account.tenant_id, account.persona_id)
    if not _usable(db.get(ApiKey, account.api_key_id)):
        raise _error(409, "api_key_not_active", "请更换有效的渠道专用 API Key")


@router.post("/{account_id}/start", response_model=ChannelRead)
def start_channel(account_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    _require_owner(principal)
    account = _account(db, principal.tenant.id, account_id)
    _start_check(db, account)
    if not account.enabled:
        account.enabled = True
        account.started_at = datetime.now(UTC)
        db.commit()
    return _response(db, account, principal)


@router.post("/{account_id}/stop", response_model=ChannelRead)
def stop_channel(account_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    _require_owner(principal)
    account = _account(db, principal.tenant.id, account_id)
    account.enabled = False
    db.commit()
    return _response(db, account, principal)


@router.post("/{account_id}/reconnect", response_model=ChannelRead)
def reconnect_channel(account_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    _require_owner(principal)
    account = _account(db, principal.tenant.id, account_id)
    if not account.enabled:
        raise _error(409, "channel_stopped", "请先启动渠道")
    _start_check(db, account)
    if account.platform == "wecom_kf":
        from datetime import timedelta
        from hashlib import sha256
        from uuid import uuid4

        now = datetime.now(UTC)
        # Manual reconnection resumes the stored cursor; a callback token is optional.
        db.add(
            WeComWake(
                channel_id=account.id,
                token_hash=sha256(uuid4().bytes).hexdigest(),
                token_ciphertext="",
                notified_at=now - timedelta(minutes=10),
                due_at=now,
            )
        )
    else:
        # A fresh reply confirms a direct connection. WeCom resumes the same activation
        # so it can drain both its stored cursor and replies already in the outbox.
        account.started_at = datetime.now(UTC)
    db.commit()
    return _response(db, account, principal)
