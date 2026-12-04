import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import String, case, cast, func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import CurrentPrincipal, DatabaseSession, Principal
from app.api.platform_admin import record_platform_audit, require_platform_permission
from app.billing import commercial, finance, payments, refund_workflow
from app.billing.alipay_checkout import get_alipay_provider
from app.billing.alipay_wire import _form
from app.billing.money import currency_minor_unit_exponent
from app.billing.payment_journal import pending_topup_refunds_minor, wallet_balance_minor
from app.billing.payment_provider import ProviderEvent, simulator_enabled, wallet_mode
from app.billing.wechat_native import get_native_provider
from app.core.config import get_settings
from app.models.billing import BillingAuditEvent, BillingPlan, TenantBillingPolicy
from app.models.identity import Tenant, User
from app.models.payments import PaymentOrder, PaymentRefund
from app.schemas.payments import (
    CancellationRead,
    DifferenceReview,
    InvoiceCreate,
    OrderCreate,
    OrderQueryRead,
    OrderRead,
    PaymentReconciliationCreate,
    PolicyRead,
    PolicyUpdate,
    RefundCreate,
    RefundDecision,
    RefundRead,
)

router = APIRouter(tags=["订单与结算"])
IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")
]
PageLimit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def billing_manager(principal: CurrentPrincipal) -> Principal:
    if principal.membership.role not in {"owner", "admin"}:
        raise HTTPException(
            403,
            detail={"code": "billing_manager_required", "message": "需要工作空间账务管理权限"},
        )
    return principal


BillingManager = Annotated[Principal, Depends(billing_manager)]


@router.post("/billing/orders", response_model=OrderRead, status_code=201)
def create_order(
    payload: OrderCreate,
    principal: BillingManager,
    db: DatabaseSession,
    idempotency_key: IdempotencyKey,
):
    order = payments.create_order(
        db,
        principal.tenant.id,
        actor_user_id=principal.user.id,
        idempotency_key=idempotency_key,
        **payload.model_dump(),
    )
    db.commit()
    return order


@router.get("/billing/orders", response_model=list[OrderRead])
def list_orders(
    principal: CurrentPrincipal, db: DatabaseSession, limit: PageLimit = 50, offset: Offset = 0
):
    return db.scalars(
        select(PaymentOrder)
        .where(PaymentOrder.tenant_id == principal.tenant.id)
        .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()


@router.get("/billing/orders/{order_id}", response_model=OrderRead)
def get_order(order_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    order = db.scalar(
        select(PaymentOrder).where(
            PaymentOrder.id == order_id, PaymentOrder.tenant_id == principal.tenant.id
        )
    )
    if order is None:
        raise HTTPException(404, detail={"code": "order_not_found", "message": "找不到订单"})
    return order


@router.post("/billing/orders/{order_id}/query", response_model=OrderQueryRead)
def query_order(order_id: UUID, principal: BillingManager, db: DatabaseSession):
    order = payments.query_order(db, principal.tenant.id, order_id, actor_user_id=principal.user.id)
    db.commit()
    return order


@router.post("/billing/orders/{order_id}/refunds", response_model=RefundRead, status_code=201)
def request_refund(
    order_id: UUID,
    payload: RefundCreate,
    principal: BillingManager,
    db: DatabaseSession,
    idempotency_key: IdempotencyKey,
):
    refund = payments.request_refund(
        db,
        principal.tenant.id,
        order_id,
        amount_minor=payload.amount_minor,
        reason=payload.reason,
        actor_user_id=principal.user.id,
        idempotency_key=idempotency_key,
    )
    db.commit()
    return refund


async def callback_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > payments.PAYMENT_EVENT_MAX_BYTES:
            raise HTTPException(413, detail="支付通知超过大小限制")
        body.extend(chunk)
    return bytes(body)


@router.post(
    "/billing/payments/simulator/webhook",
    description="仅供测试商户使用。X-Payment-Signature 为原始请求体的 HMAC-SHA256 十六进制值。",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ProviderEvent.model_json_schema()}},
        }
    },
)
def payment_webhook(
    db: DatabaseSession,
    raw_body: Annotated[bytes, Depends(callback_body)],
    signature: Annotated[str, Header(alias="X-Payment-Signature")],
) -> dict:
    order = payments.accept_callback(db, raw_body, signature)
    db.commit()
    return {"id": order.id, "state": order.state}


@router.post("/billing/orders/{order_id}/wechat-native")
def wechat_checkout(order_id: UUID, principal: BillingManager, db: DatabaseSession):
    provider = get_native_provider()
    order = payments.order_for_checkout(db, principal.tenant.id, order_id)
    checkout = provider.checkout(order)
    db.commit()
    return checkout


@router.post("/billing/payments/wechat-native/notify", status_code=204)
def wechat_notify(request: Request, db: DatabaseSession,
                  raw: Annotated[bytes, Depends(callback_body)]):
    provider = get_native_provider()
    try:
        if str(json.loads(raw).get("event_type", "")).startswith("REFUND."):
            order_id, refund_id = provider.wire.notification_refund_ids(raw, request.headers)
            order = refund_workflow.platform_order(db, order_id)
            refund = refund_workflow.order_refund(db, order, refund_id)
            if order.provider != provider.name or order.merchant_id != provider.merchant_id:
                raise ValueError("refund merchant mismatch")
            event = provider.wire.verify_refund(
                raw, request.headers, order_id=order_id, refund_id=refund_id,
                total_minor=order.amount_minor, amount_minor=refund.amount_minor,
                transaction_id=order.provider_reference, currency=order.currency,
                provider_refund_id=refund.provider_reference, allow_abnormal=True,
            )
            if event:
                payments._apply_event(db, order, event, provider)
            elif refund.state == "pending":
                refund.accepted_at = refund.accepted_at or datetime.now(UTC)
                refund.next_check_at = datetime.now(UTC)
                refund.channel_message = "微信退款异常，请在商户平台核对"
            db.commit()
            return
        order_id = provider.wire.notification_order(raw, request.headers)
        tenant_id = db.scalar(select(PaymentOrder.tenant_id).where(PaymentOrder.id == order_id))
        if tenant_id is None:
            raise HTTPException(404, detail="payment_order_not_found")
        order = payments._locked_order(db, tenant_id, order_id)
        event = provider.wire.verify_payment(
            raw, request.headers, order_id=order.id, amount_minor=order.amount_minor,
            currency=order.currency, transaction_id=order.provider_reference,
        )
    except (TypeError, ValueError, KeyError, AttributeError):
        raise HTTPException(400, detail="微信支付通知核验失败") from None
    payments._apply_event(db, order, event, provider)
    db.commit()


@router.post("/billing/orders/{order_id}/alipay-page")
def alipay_checkout(order_id: UUID, principal: BillingManager, db: DatabaseSession):
    provider = get_alipay_provider()
    order = payments.order_for_checkout(db, principal.tenant.id, order_id)
    return provider.checkout(order)


@router.post("/billing/payments/alipay/notify", response_class=PlainTextResponse)
def alipay_notify(db: DatabaseSession, raw: Annotated[bytes, Depends(callback_body)]):
    provider = get_alipay_provider()
    try:
        order_id = UUID(hex=_form(raw)["out_trade_no"])
        # Read the immutable amount first. A valid signature is required before taking any lock.
        row = db.execute(select(PaymentOrder.tenant_id, PaymentOrder.amount_minor).where(
            PaymentOrder.id == order_id, PaymentOrder.provider == provider.name,
        )).one_or_none()
        if row is None:
            raise ValueError("unknown payment")
        event = provider.wire.verify_payment(
            raw, expected_order_id=order_id, expected_amount_minor=row.amount_minor,
        )
    except (KeyError, ValueError, TypeError):
        raise HTTPException(400, detail="支付宝通知核验失败") from None
    order = payments._locked_order(db, row.tenant_id, order_id)
    payments._apply_event(db, order, event, provider)
    db.commit()
    return "success"


def _policy(db: DatabaseSession, tenant_id: UUID) -> PolicyRead:
    policy = db.get(TenantBillingPolicy, tenant_id)
    currency = policy.currency if policy else "CNY"
    return PolicyRead(
        currency=currency,
        currency_exponent=currency_minor_unit_exponent(currency),
        overage_enabled=bool(
            policy and policy.overage_enabled and policy.overage_wallet_mode == wallet_mode()
        ),
        overage_budget_minor=policy.overage_budget_minor if policy else 0,
        overage_resource_codes=(policy.overage_resource_codes or []) if policy else [],
        overage_effective_at=policy.overage_effective_at if policy else None,
        overage_collection_available=commercial.overage_collection_available(),
        simulator_enabled=simulator_enabled(),
        alipay_page_enabled=get_settings().alipay_page_enabled,
        wechat_native_enabled=get_settings().wechat_native_enabled,
        last_subscription_term=commercial.latest_subscription_term(
            db, tenant_id, datetime.now(UTC)
        ),
        balance_minor=wallet_balance_minor(db, tenant_id, currency, wallet_mode()),
        pending_refunds_minor=pending_topup_refunds_minor(db, tenant_id, currency),
    )


@router.get("/billing/policy", response_model=PolicyRead)
def get_policy(principal: CurrentPrincipal, db: DatabaseSession):
    return _policy(db, principal.tenant.id)


@router.put("/billing/policy", response_model=PolicyRead)
def set_policy(payload: PolicyUpdate, principal: BillingManager, db: DatabaseSession):
    commercial.set_overage_policy(
        db,
        principal.tenant.id,
        actor_user_id=principal.user.id,
        enabled=payload.overage_enabled,
        budget_minor=payload.overage_budget_minor,
        resource_codes=payload.overage_resource_codes,
    )
    db.commit()
    return _policy(db, principal.tenant.id)


@router.post("/billing/subscription/cancel", response_model=CancellationRead)
def cancel_subscription(principal: BillingManager, db: DatabaseSession):
    subscription = commercial.cancel_subscription(
        db, principal.tenant.id, actor_user_id=principal.user.id
    )
    db.commit()
    return subscription


@router.get("/billing/statement")
def tenant_statement(
    principal: CurrentPrincipal, db: DatabaseSession, limit: PageLimit = 50, offset: Offset = 0
) -> dict:
    return finance.tenant_statement(db, principal.tenant.id, limit=limit, offset=offset)


@router.post("/billing/invoices", status_code=201)
def request_invoice(payload: InvoiceCreate, principal: BillingManager, db: DatabaseSession) -> dict:
    invoice = finance.request_invoice(
        db, principal.tenant.id, principal.user.id, **payload.model_dump()
    )
    db.commit()
    return invoice


def _order_benefit_status():
    # Earlier conflict evidence also exists as an immutable audit event.
    audit_conflict = (
        select(BillingAuditEvent.id)
        .where(
            BillingAuditEvent.tenant_id == PaymentOrder.tenant_id,
            BillingAuditEvent.action == "paid_term_conflict",
            BillingAuditEvent.subject_type == "payment_order",
            func.replace(BillingAuditEvent.subject_id, "-", "")
            == func.replace(cast(PaymentOrder.id, String), "-", ""),
        )
        .exists()
    )
    conflict = or_(
        PaymentOrder.pricing_snapshot["benefit_status"].as_string() == "conflict", audit_conflict
    )
    return case(
        (PaymentOrder.kind == "topup", "not_applicable"),
        (PaymentOrder.payment_tx_id.is_(None), "unpaid"),
        (
            conflict,
            case(
                (PaymentOrder.refunded_minor == PaymentOrder.amount_minor, "conflict_refunded"),
                (PaymentOrder.refunded_minor > 0, "conflict_partial"),
                else_="conflict_pending",
            ),
        ),
        (PaymentOrder.pricing_snapshot["benefit_status"].as_string() == "revoked", "revoked"),
        (PaymentOrder.refunded_minor == PaymentOrder.amount_minor, "revoked"),
        (PaymentOrder.subscription_id.is_not(None), "granted"),
        else_="unconfirmed",
    )


@router.get("/admin/billing/orders")
def platform_order_records(
    principal: CurrentPrincipal,
    db: DatabaseSession,
    limit: PageLimit = 30,
    offset: Offset = 0,
    q: Annotated[str, Query(max_length=160)] = "",
    provider: Literal["wechat_native", "alipay_page", "simulator"] | None = None,
    state: Literal["pending", "paid", "failed", "partially_refunded", "refunded"] | None = None,
    benefit: Literal["pending", "conflict_partial", "conflict_refunded", "granted", "revoked"]
    | None = None,
    refund_state: Literal["requested", "rejected", "pending", "failed", "refunded"] | None = None,
) -> dict:
    require_platform_permission(principal, "platform.billing.read")
    conditions = []
    benefit_status = _order_benefit_status()
    if benefit:
        conditions.append(benefit_status.in_(("conflict_pending", "conflict_partial"))
                          if benefit == "pending" else benefit_status == benefit)
    if provider:
        conditions.append(PaymentOrder.provider == provider)
    if state:
        conditions.append(PaymentOrder.state == state)
    if refund_state:
        conditions.append(select(PaymentRefund.id).where(
            PaymentRefund.order_id == PaymentOrder.id, PaymentRefund.state == refund_state
        ).exists())
    if term := q.strip():
        matches = [PaymentOrder.provider_reference == term]
        try:
            identifier = UUID(term)
        except ValueError:
            pass
        else:
            matches.extend([PaymentOrder.id == identifier, PaymentOrder.tenant_id == identifier])
        conditions.append(or_(*matches))
    total = db.scalar(select(func.count(PaymentOrder.id)).where(*conditions)) or 0
    can_read_tenants = "platform.tenants.read" in principal.platform_permissions
    rows = db.execute(
        select(PaymentOrder, BillingPlan.name, Tenant.name, benefit_status)
        .outerjoin(BillingPlan, BillingPlan.id == PaymentOrder.plan_id)
        .join(Tenant, Tenant.id == PaymentOrder.tenant_id)
        .where(*conditions)
        .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    refunds = finance.refunds_for_orders(db, [order.id for order, _, _, _ in rows])
    buyers = {}
    if rows and "platform.users.read" in principal.platform_permissions:
        # Use the order creator, including historic orders, even if membership has since changed.
        buyers = {
            (tenant_id, subject): {"name": name, "email": email}
            for tenant_id, subject, name, email in db.execute(
                select(
                    BillingAuditEvent.tenant_id,
                    BillingAuditEvent.subject_id,
                    User.display_name,
                    User.email,
                )
                .join(User, User.id == BillingAuditEvent.actor_user_id)
                .where(
                    BillingAuditEvent.action == "payment_order_created",
                    BillingAuditEvent.subject_type == "payment_order",
                    BillingAuditEvent.subject_id.in_([str(order.id) for order, _, _, _ in rows]),
                )
            )
        }
    return {
        "total": total,
        "items": [
            {
                "id": order.id,
                "tenant_id": order.tenant_id,
                "tenant_name": tenant_name if can_read_tenants else None,
                "benefit_status": benefit,
                "subscription_id": order.subscription_id,
                "buyer": buyers.get((order.tenant_id, str(order.id))),
                "kind": order.kind,
                "plan_name": plan_name,
                "billing_interval": order.pricing_snapshot.get("billing_interval"),
                "provider": order.provider,
                "provider_reference": order.provider_reference,
                "state": order.state,
                "amount_minor": order.amount_minor,
                "refunded_minor": order.refunded_minor,
                "refunds": refunds[order.id],
                "currency": order.currency,
                "currency_exponent": order.currency_exponent,
                "created_at": order.created_at,
                "paid_at": order.paid_at,
            }
            for order, plan_name, tenant_name, benefit in rows
        ],
    }


@router.post("/admin/billing/orders/{order_id}/refunds", response_model=RefundRead, status_code=201)
def admin_initiate_refund(order_id: UUID, payload: RefundCreate, principal: CurrentPrincipal,
                          db: DatabaseSession, idempotency_key: IdempotencyKey):
    require_platform_permission(principal, "platform.billing.manage")
    order = refund_workflow.platform_order(db, order_id)
    refund = payments.request_refund(
        db, order.tenant_id, order.id, amount_minor=payload.amount_minor, reason=payload.reason,
        origin="platform",
        idempotency_key=idempotency_key, actor_user_id=principal.user.id,
    )
    return _decide_refund(db, order, refund, "approve", principal.user.id, payload.reason)


@router.post("/admin/billing/orders/{order_id}/refunds/{refund_id}", response_model=RefundRead)
def admin_process_refund(order_id: UUID, refund_id: UUID, payload: RefundDecision,
                         principal: CurrentPrincipal, db: DatabaseSession):
    require_platform_permission(principal, "platform.billing.manage")
    order = refund_workflow.platform_order(db, order_id)
    refund = refund_workflow.order_refund(db, order, refund_id)
    return _decide_refund(db, order, refund, payload.action, principal.user.id, payload.note)


def _decide_refund(db, order, refund, action, actor, note):
    if action in {"approve", "reject"}:
        changed = refund_workflow.review(db, order, refund, action, actor, note)
        # Commit approval and its stable merchant refund number before making any external request.
        order_id, refund_id = order.id, refund.id
        db.commit()
        if not changed or action == "reject" or order.provider == "simulator":
            return refund
        action = "due"
    else:
        order_id, refund_id = order.id, refund.id
    refund = refund_workflow.process(db, order_id, refund_id, action=action)
    db.commit()
    return refund


@router.get("/admin/billing/payment-reconciliations")
def list_reconciliations(
    principal: CurrentPrincipal, db: DatabaseSession, limit: PageLimit = 50
) -> list[dict]:
    require_platform_permission(principal, "platform.billing.read")
    return finance.list_reports(db, limit=limit)


@router.get("/admin/billing/payment-reconciliations/{run_id}")
def get_reconciliation(run_id: UUID, principal: CurrentPrincipal, db: DatabaseSession) -> dict:
    require_platform_permission(principal, "platform.billing.read")
    return finance.get_report(db, run_id)


def reconciliation_session(db: DatabaseSession) -> Session:
    # Establish the report snapshot before authentication first queries this session.
    if db.get_bind().dialect.name == "postgresql":
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    return db


@router.post("/admin/billing/payment-reconciliations", status_code=201)
def reconcile_day(
    payload: PaymentReconciliationCreate,
    db: Annotated[Session, Depends(reconciliation_session)],
    principal: CurrentPrincipal,
    request: Request,
) -> dict:
    require_platform_permission(principal, "platform.billing.manage")
    run = finance.reconcile_day(db, principal.user.id, payload.business_date,
                                payload.provider, payload.merchant_id)
    record_platform_audit(
        db,
        actor_user_id=principal.user.id,
        target_user_id=None,
        action="platform.billing.payment_reconciliation.run",
        resource_type="payment_reconciliation",
        resource_id=str(run["id"]),
        reason="执行支付渠道日终对账",
        request_id=request.state.request_id,
        details={"business_date": str(payload.business_date), "provider": payload.provider},
    )
    db.commit()
    return run


@router.post("/admin/billing/payment-reconciliations/{run_id}/differences/{difference_id}/review")
def review_difference(
    run_id: UUID,
    difference_id: UUID,
    payload: DifferenceReview,
    principal: CurrentPrincipal,
    db: DatabaseSession,
    request: Request,
) -> dict:
    require_platform_permission(principal, "platform.billing.manage")
    result = finance.review_difference(db, principal.user.id, run_id, difference_id, payload.note)
    record_platform_audit(
        db,
        actor_user_id=principal.user.id,
        target_user_id=None,
        action="platform.billing.payment_reconciliation.review",
        resource_type="payment_difference",
        resource_id=str(difference_id),
        reason=payload.note,
        request_id=request.state.request_id,
        details={"run_id": str(run_id)},
    )
    db.commit()
    return result
