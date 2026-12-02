from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import CurrentPrincipal, DatabaseSession, Principal
from app.core.security import hash_secret, new_api_key
from app.models.channel import ChannelAccount
from app.models.identity import ApiKey
from app.schemas.api_key import ApiKeyCreated, ApiKeyCreateRequest, ApiKeyRead

router = APIRouter(prefix="/api-keys", tags=["用户级 API 密钥"])


def _create_record(
    principal: Principal,
    name: str,
    expires_at: datetime | None,
) -> tuple[ApiKey, str]:
    secret = new_api_key()
    record = ApiKey(
        id=uuid4(),
        tenant_id=principal.tenant.id,
        user_id=principal.user.id,
        name=name,
        key_prefix=secret[:16],
        key_hash=hash_secret(secret),
        status="active",
        expires_at=expires_at,
    )
    return record, secret


def _created_response(record: ApiKey, secret: str) -> ApiKeyCreated:
    return ApiKeyCreated(
        api_key=ApiKeyRead.model_validate(record),
        secret=secret,
    )


def _owned_key(db: Session, principal: Principal, key_id: UUID) -> ApiKey | None:
    return db.scalar(
        select(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.user_id == principal.user.id,
            ApiKey.tenant_id == principal.tenant.id,
        )
        .with_for_update()
    )


@router.post("", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: ApiKeyCreateRequest,
    principal: CurrentPrincipal,
    db: DatabaseSession,
) -> ApiKeyCreated:
    expires_at = (
        datetime.now(UTC) + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days
        else None
    )
    record, secret = _create_record(principal, payload.name, expires_at)
    db.add(record)
    db.commit()
    db.refresh(record)
    return _created_response(record, secret)


@router.get("", response_model=list[ApiKeyRead])
def list_api_keys(
    principal: CurrentPrincipal,
    db: DatabaseSession,
) -> list[ApiKeyRead]:
    records = db.scalars(
        select(ApiKey)
        .where(
            ApiKey.user_id == principal.user.id,
            ApiKey.tenant_id == principal.tenant.id,
            ~select(ChannelAccount.id)
            .where(
                ChannelAccount.api_key_id == ApiKey.id,
                ChannelAccount.platform == "wecom_kf",
            )
            .exists(),
        )
        .order_by(ApiKey.created_at.desc())
    ).all()
    now = datetime.now(UTC)
    result = []
    for record in records:
        item = ApiKeyRead.model_validate(record)
        if record.status == "active" and record.expires_at is not None:
            expires_at = record.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at <= now:
                item.status = "expired"
        result.append(item)
    return result


def _bound_channel(db: Session, principal: Principal, key_id: UUID) -> ChannelAccount | None:
    channel = db.scalar(
        select(ChannelAccount)
        .where(
            ChannelAccount.tenant_id == principal.tenant.id,
            ChannelAccount.api_key_id == key_id,
        )
        .with_for_update()
    )
    if channel is not None and (
        channel.platform == "wecom_kf" or principal.membership.role != "owner"
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "channel_key_managed", "message": "无权更改此渠道密钥"},
        )
    return channel


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    key_id: UUID,
    principal: CurrentPrincipal,
    db: DatabaseSession,
) -> Response:
    record = _owned_key(db, principal, key_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "api_key_not_found", "message": "API 密钥不存在"},
        )
    _bound_channel(db, principal, key_id)
    if record.status == "active":
        record.status = "revoked"
        record.revoked_at = datetime.now(UTC)
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{key_id}/rotate", response_model=ApiKeyCreated)
def rotate_api_key(
    key_id: UUID,
    principal: CurrentPrincipal,
    db: DatabaseSession,
) -> ApiKeyCreated:
    record = _owned_key(db, principal, key_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "api_key_not_found", "message": "API 密钥不存在"},
        )

    now = datetime.now(UTC)
    expires_at = record.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if record.status != "active" or (expires_at is not None and expires_at <= now):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "api_key_not_active", "message": "只有有效密钥可以轮换"},
        )

    channel = _bound_channel(db, principal, key_id)
    new_record, secret = _create_record(principal, record.name, record.expires_at)
    record.status = "revoked"
    record.revoked_at = now
    db.add(new_record)
    if channel is not None:
        db.flush()
        channel.api_key_id = new_record.id
    db.commit()
    db.refresh(new_record)
    return _created_response(new_record, secret)
