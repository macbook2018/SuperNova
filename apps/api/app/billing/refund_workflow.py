"""Review refund requests and recover approved transfers using their original merchant IDs."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import HTTPException
from sqlalchemy import select

from app.billing import payments
from app.billing.payment_provider import get_payment_provider
from app.core.config import get_settings
from app.db.session import SessionLocal, get_db
from app.models.billing import BillingAuditEvent
from app.models.payments import PaymentOrder, PaymentRefund

log = structlog.get_logger()


def platform_order(db, order_id):
    tenant_id = db.scalar(select(PaymentOrder.tenant_id).where(PaymentOrder.id == order_id))
    if tenant_id is None:
        raise HTTPException(404, detail="找不到订单")
    return payments._locked_order(db, tenant_id, order_id)


def order_refund(db, order, refund_id):
    refund = db.scalar(
        select(PaymentRefund)
        .where(PaymentRefund.id == refund_id, PaymentRefund.order_id == order.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if refund is None:
        raise HTTPException(404, detail="找不到此订单的退款申请")
    return refund


def review(db, order, refund, action, actor_id, note=""):
    if refund.state != "requested":
        if action == "reject" and refund.state == "rejected":
            return False
        if action == "approve" and refund.state in {"pending", "failed", "refunded"}:
            return False
        raise HTTPException(409, detail="退款申请已经处理，请刷新订单")
    if action == "reject" and not note.strip():
        raise HTTPException(422, detail="请填写拒绝原因")
    now = datetime.now(UTC)
    if action == "approve" and order.provider == "simulator":
        provider = get_payment_provider(order.provider)
        if order.merchant_id != provider.merchant_id:
            raise HTTPException(409, detail="测试商户与订单不匹配")
        provider.stage_instruction(db, order, refund)
    refund.state = "pending" if action == "approve" else "rejected"
    refund.reviewed_by_user_id = actor_id
    refund.reviewed_at = now
    refund.review_note = note or None
    if refund.state == "pending" and order.provider != "simulator":
        refund.next_check_at = now
    db.add(
        BillingAuditEvent(
            tenant_id=order.tenant_id,
            actor_user_id=actor_id,
            action=f"payment_refund_{action}",
            subject_type="payment_refund",
            subject_id=str(refund.id),
            reason=note or None,
            metadata_json={"order_id": str(order.id), "amount_minor": refund.amount_minor},
        )
    )
    return True


def process(db, order_id, refund_id, *, action):
    order = platform_order(db, order_id)
    refund = order_refund(db, order, refund_id)
    if refund.state in {"refunded", "failed"}:
        return refund
    if refund.state != "pending":
        raise HTTPException(409, detail="只有已批准的退款可以提交渠道或查询")
    now = datetime.now(UTC)
    if action == "due":
        due = refund.next_check_at
        if due is None or (due if due.tzinfo else due.replace(tzinfo=UTC)) > now:
            return refund
    if order.provider == "simulator":
        payments.query_order(db, order.tenant_id, order.id)
        return refund
    submit = action == "retry" or (action == "due" and not refund.accepted_at)
    try:
        provider = get_payment_provider(order.provider)
        if provider.name != order.provider or provider.merchant_id != order.merchant_id:
            raise HTTPException(409, detail="退款商户与原订单不匹配，请核对支付配置")
        event, message = provider.process_refund(order, refund, submit=submit)
    except HTTPException as exc:
        # A timeout can follow a successful transfer. Keep the hold and the same refund ID.
        refund.channel_message = str(exc.detail)[:300]
        refund.next_check_at = now + timedelta(minutes=5)
        return refund
    if submit and not refund.accepted_at:
        refund.accepted_at = now
    refund.channel_message = message or None
    refund.next_check_at = now + timedelta(minutes=1)
    if event:
        payments._apply_event(db, order, event, provider)
    return refund


def recover_due(session_factory=SessionLocal):
    with session_factory() as db:
        due = db.execute(
            select(PaymentRefund.order_id, PaymentRefund.id)
            .where(
                PaymentRefund.state == "pending", PaymentRefund.next_check_at <= datetime.now(UTC)
            )
            .order_by(PaymentRefund.next_check_at, PaymentRefund.id)
            .limit(16)
        ).all()
    for order_id, refund_id in due:
        with session_factory() as db:
            try:
                process(db, order_id, refund_id, action="due")
                db.commit()
            except Exception:
                log.exception("refund_recovery_error", refund_id=str(refund_id))


@asynccontextmanager
async def refund_lifespan(app):
    settings = get_settings()
    if get_db in app.dependency_overrides or not (
        settings.wechat_native_enabled or settings.alipay_page_enabled
    ):
        yield
        return

    async def poll():
        while True:
            await asyncio.sleep(20)
            try:
                await asyncio.to_thread(recover_due)
            except Exception:
                log.exception("refund_recovery_poll_failed")

    task = asyncio.create_task(poll())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
