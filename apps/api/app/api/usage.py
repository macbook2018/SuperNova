from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import case, func, select

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.models.usage import UsageRecord
from app.schemas.usage import UsageRecordRead, UsageSummary, UsageTotals

router = APIRouter(prefix="/usage", tags=["Token 用量"])


def _totals(
    db: Any,
    tenant_id: UUID,
    user_id: UUID,
    channel_account_id: UUID | None,
    since: datetime | None = None,
) -> UsageTotals:
    statement = select(
        func.count(UsageRecord.id),
        func.coalesce(func.sum(case((UsageRecord.status == "succeeded", 1), else_=0)), 0),
        func.coalesce(func.sum(case((UsageRecord.status != "succeeded", 1), else_=0)), 0),
        func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
        func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
        func.coalesce(func.sum(UsageRecord.total_tokens), 0),
        func.coalesce(func.sum(case((UsageRecord.total_tokens.is_(None), 1), else_=0)), 0),
        func.count().filter(UsageRecord.request_type == "chat").label("chat_requests"),
        func.count()
        .filter(UsageRecord.request_type == "audio_transcription")
        .label("asr_requests"),
    ).where(
        UsageRecord.tenant_id == tenant_id,
        UsageRecord.user_id == user_id,
    )
    if since is not None:
        statement = statement.where(UsageRecord.created_at >= since)
    if channel_account_id is not None:
        statement = statement.where(UsageRecord.channel_account_id == channel_account_id)
    row = db.execute(statement).one()
    return UsageTotals(
        requests=int(row[0]),
        chat_requests=row.chat_requests,
        audio_transcriptions=row.asr_requests,
        successful_requests=int(row[1]),
        failed_requests=int(row[2]),
        prompt_tokens=int(row[3]),
        completion_tokens=int(row[4]),
        total_tokens=int(row[5]),
        unmetered_requests=int(row[6]),
    )


@router.get("/summary", response_model=UsageSummary)
def usage_summary(
    principal: CurrentPrincipal,
    db: DatabaseSession,
    channel_account_id: UUID | None = None,
) -> UsageSummary:
    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return UsageSummary(
        channel_account_id=channel_account_id,
        month_start=month_start,
        current_month=_totals(
            db, principal.tenant.id, principal.user.id, channel_account_id, month_start
        ),
        all_time=_totals(db, principal.tenant.id, principal.user.id, channel_account_id),
    )


@router.get("/records", response_model=list[UsageRecordRead])
def usage_records(
    principal: CurrentPrincipal,
    db: DatabaseSession,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100000),
    channel_account_id: UUID | None = None,
) -> list[UsageRecordRead]:
    query = select(UsageRecord).where(
        UsageRecord.tenant_id == principal.tenant.id,
        UsageRecord.user_id == principal.user.id,
    )
    if channel_account_id is not None:
        query = query.where(UsageRecord.channel_account_id == channel_account_id)
    records = db.scalars(
        query.order_by(UsageRecord.created_at.desc(), UsageRecord.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [UsageRecordRead.model_validate(record) for record in records]
