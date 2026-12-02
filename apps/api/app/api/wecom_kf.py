import base64
import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.core.secret_encryption import decrypt_provider_api_key, encrypt_provider_api_key
from app.models.channel import ChannelAccount
from app.models.wecom_kf import WeComBinding, WeComWake
from app.wecom.protocol import CallbackError, Credentials, decrypt_callback, parse_xml

router = APIRouter(prefix="/channels/wecom-kf", tags=["微信客服"])


class WeComCredentialsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    corp_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    app_secret: SecretStr = Field(min_length=1, max_length=256)
    token: SecretStr = Field(min_length=1, max_length=32)
    encoding_aes_key: SecretStr

    @field_validator("encoding_aes_key")
    @classmethod
    def valid_aes_key(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if len(raw) != 43 or len(base64.b64decode(raw + "=", validate=True)) != 32:
            raise ValueError("EncodingAESKey 需为 43 位有效 Base64 字符")
        return value


def _account(db, account_id, tenant_id=None):
    query = select(ChannelAccount).where(
        ChannelAccount.id == account_id,
        ChannelAccount.platform == "wecom_kf",
        ChannelAccount.mode == "official",
    )
    if tenant_id is not None:
        query = query.where(ChannelAccount.tenant_id == tenant_id)
    account = db.scalar(query)
    if account is None:
        raise HTTPException(404, "微信客服渠道不存在")
    return account


def verified_binding(db, account, binding, *, lock=False):
    # An internal WeCom application has one callback URL for all its assigned open_kfids.
    query = (
        select(WeComBinding)
        .join(ChannelAccount, ChannelAccount.id == WeComBinding.channel_id)
        .where(
            ChannelAccount.tenant_id == account.tenant_id,
            WeComBinding.app_scope == binding.app_scope,
            WeComBinding.verified_at.is_not(None),
        )
        .order_by(WeComBinding.verified_at.desc(), WeComBinding.channel_id)
        .limit(1)
    )
    anchor = db.scalar(query)
    if lock and anchor is not None and anchor.channel_id != account.id:
        # Start already holds its own account lock. Hold the shared callback
        # credential in place as well until the dependent account is enabled.
        anchor = db.scalar(query.with_for_update(read=True, of=WeComBinding))
    return anchor


def _setup(db, account, binding):
    anchor = verified_binding(db, account, binding) if binding else None
    callback_id = anchor.channel_id if anchor else account.id
    return {
        "configured": binding is not None,
        "callback_verified": anchor is not None,
        "callback_path": f"/channels/wecom-kf/{callback_id}/callback",
    }


@router.get("/{account_id}/setup")
def setup(account_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    account = _account(db, account_id, principal.tenant.id)
    return _setup(db, account, db.get(WeComBinding, account.id))


@router.post("/{account_id}/credentials")
def credentials(
    account_id: UUID,
    payload: WeComCredentialsInput,
    principal: CurrentPrincipal,
    db: DatabaseSession,
):
    from app.api.channel_accounts import _require_owner

    _require_owner(principal)
    account = _account(db, account_id, principal.tenant.id)
    binding = db.scalar(
        select(WeComBinding).where(WeComBinding.channel_id == account.id).with_for_update()
    )
    db.refresh(account, with_for_update=True)
    if binding is None:
        binding = db.get(WeComBinding, account.id)
    if binding and binding.corp_id != payload.corp_id:
        raise HTTPException(409, "更换企业需新建渠道")
    data = {
        name: getattr(payload, name).get_secret_value()
        for name in ("app_secret", "token", "encoding_aes_key")
    }
    serialized = json.dumps(data, sort_keys=True)
    scope = hashlib.sha256((payload.corp_id + "\0" + serialized).encode()).hexdigest()
    ciphertext = encrypt_provider_api_key(serialized)
    if binding is None:
        binding = WeComBinding(
            channel_id=account.id, corp_id=payload.corp_id, credentials=ciphertext, app_scope=scope
        )
        db.add(binding)
    else:
        if binding.app_scope != scope:
            if account.enabled:
                raise HTTPException(409, "请先停用渠道，再更新微信客服凭据")
            anchor = verified_binding(db, account, binding)
            if (
                anchor is not None
                and anchor.channel_id == account.id
                and db.scalar(
                    select(ChannelAccount.id)
                    .join(WeComBinding, WeComBinding.channel_id == ChannelAccount.id)
                    .where(
                        ChannelAccount.tenant_id == account.tenant_id,
                        ChannelAccount.enabled.is_(True),
                        WeComBinding.app_scope == binding.app_scope,
                    )
                    .limit(1)
                )
            ):
                raise HTTPException(409, "请先停用共享此微信客服回调的渠道，再更新凭据")
            binding.verified_at = None
        binding.credentials, binding.app_scope = ciphertext, scope
    db.commit()
    return _setup(db, account, binding)


def load_config(binding):
    return Credentials(
        corp_id=binding.corp_id, **json.loads(decrypt_provider_api_key(binding.credentials))
    )


def _callback_account(account_id, db):
    account = _account(db, account_id)
    binding = db.get(WeComBinding, account.id)
    if binding is None:
        raise HTTPException(404, "回调尚未配置")
    return account, binding


@router.get("/{account_id}/callback")
def verify(
    account_id: UUID,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    echostr: str,
    db: DatabaseSession,
):
    _, binding = _callback_account(account_id, db)
    try:
        answer = decrypt_callback(load_config(binding), msg_signature, timestamp, nonce, echostr)
    except CallbackError:
        raise HTTPException(403, "微信客服回调校验失败") from None
    verified = db.execute(
        update(WeComBinding)
        .where(
            WeComBinding.channel_id == account_id,
            WeComBinding.app_scope == binding.app_scope,
        )
        .values(verified_at=datetime.now(UTC))
    )
    if verified.rowcount != 1:
        raise HTTPException(409, "回调凭据已变更，请重新验证")
    db.commit()
    return Response(answer, media_type="text/plain")


@router.post("/{account_id}/callback")
async def receive(
    account_id: UUID,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    request: Request,
    db: DatabaseSession,
):
    account, binding = _callback_account(account_id, db)
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > 32768:
            raise HTTPException(413, "回调过大")
        raw.extend(part)
    try:
        outer = parse_xml(bytes(raw))
        plain = decrypt_callback(
            load_config(binding), msg_signature, timestamp, nonce, outer.findtext("Encrypt") or ""
        )
        event = parse_xml(plain)
        if event.findtext("ToUserName") != binding.corp_id:
            raise CallbackError()
        if event.findtext("Event") != "kf_msg_or_event":
            return Response()
        token = event.findtext("Token") or ""
        target = event.findtext("OpenKfId")
        if target != account.account_wxid:
            account = db.scalar(
                select(ChannelAccount)
                .join(WeComBinding, WeComBinding.channel_id == ChannelAccount.id)
                .where(
                    ChannelAccount.tenant_id == account.tenant_id,
                    ChannelAccount.platform == "wecom_kf",
                    ChannelAccount.mode == "official",
                    ChannelAccount.account_wxid == target,
                    WeComBinding.app_scope == binding.app_scope,
                )
            )
        if (
            event.findtext("MsgType") != "event"
            or account is None
            or not 0 < len(token.encode()) <= 128
        ):
            raise CallbackError()
    except CallbackError:
        raise HTTPException(403, "微信客服回调校验失败") from None
    if account.enabled and account.private_enabled:
        now = datetime.now(UTC)
        digest = hashlib.sha256(token.encode()).hexdigest()
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        db.execute(
            insert(WeComWake)
            .values(
                channel_id=account.id,
                token_hash=digest,
                token_ciphertext=encrypt_provider_api_key(token),
                notified_at=now,
                due_at=now,
            )
            .on_conflict_do_nothing(index_elements=["channel_id", "token_hash"])
        )
        db.commit()
    return Response()
