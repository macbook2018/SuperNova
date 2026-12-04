"""Tenant billing statements, invoice requests and merchant settlement-day reconciliation."""

import os
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing.merchant_statements import StatementError, fetch_statement
from app.billing.money import currency_minor_unit_exponent
from app.billing.payment_provider import get_payment_provider, wallet_mode
from app.billing.statement_csv import BEIJING
from app.core.config import get_settings
from app.models.billing import (
    BillingLedgerAccount,
    BillingLedgerPosting,
    BillingLedgerTransaction,
    BillingReconciliationRun,
    TenantSubscription,
)
from app.models.finance import InvoiceRequest, PaymentDifference
from app.models.payments import PaymentOrder, PaymentRefund, SimulatorRecord

SOURCE = "simulator_statement_v1"
LIVE_SOURCE = "merchant_statement_v1"
SETTLED_ORDERS = ("paid", "partially_refunded", "refunded")


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _invoice_view(invoice: InvoiceRequest, order: PaymentOrder) -> dict:
    net = order.amount_minor - order.refunded_minor
    return {
        "id": invoice.id,
        "order_id": invoice.order_id,
        "title": invoice.title,
        "tax_id": invoice.tax_id,
        "amount_minor": invoice.amount_minor,
        "currency": invoice.currency,
        "current_net_minor": net,
        "created_at": invoice.created_at,
        "status": "requested" if net == invoice.amount_minor else "refund_review",
    }


def request_invoice(
    db: Session,
    tenant_id: UUID,
    actor_user_id: UUID,
    order_id: UUID,
    *,
    title: str,
    tax_id: str | None = None,
) -> dict:
    title, tax_id = title.strip(), (tax_id or "").strip() or None
    if not title or len(title) > 160 or (tax_id and len(tax_id) > 64):
        raise _error(422, "invalid_invoice_details", "发票抬头或税号无效")
    order = db.scalar(
        select(PaymentOrder)
        .where(PaymentOrder.id == order_id, PaymentOrder.tenant_id == tenant_id)
        .with_for_update()
    )
    if order is None:
        raise _error(404, "payment_order_not_found", "订单不存在")
    invoice = db.scalar(select(InvoiceRequest).where(InvoiceRequest.order_id == order.id))
    if invoice is not None:
        if (invoice.title, invoice.tax_id) != (title, tax_id):
            raise _error(409, "invoice_already_requested", "此订单已提交不同内容的发票申请")
        return _invoice_view(invoice, order)
    net = order.amount_minor - order.refunded_minor
    if order.state not in SETTLED_ORDERS or net <= 0:
        raise _error(409, "order_not_invoiceable", "订单没有可申请开票的已付净额")
    invoice = InvoiceRequest(
        order_id=order.id,
        actor_user_id=actor_user_id,
        title=title,
        tax_id=tax_id,
        amount_minor=net,
        currency=order.currency,
    )
    db.add(invoice)
    db.flush()
    return _invoice_view(invoice, order)


def refunds_for_orders(db: Session, order_ids):
    refunds = defaultdict(list)
    for refund in db.scalars(
        select(PaymentRefund)
        .where(PaymentRefund.order_id.in_(order_ids))
        .order_by(PaymentRefund.created_at.desc(), PaymentRefund.id.desc())
    ):
        refunds[refund.order_id].append(
            {
                "id": refund.id,
                "origin": refund.origin,
                "reason": refund.reason,
                "review_note": refund.review_note,
                "reviewed_at": refund.reviewed_at,
                "created_at": refund.created_at,
                "channel_message": refund.channel_message,
                "refund_tx_id": refund.refund_tx_id,
                "provider_reference": refund.provider_reference,
                "amount_minor": refund.amount_minor,
                "state": refund.state,
                "refunded_at": refund.refunded_at,
            }
        )
    return refunds


def tenant_statement(db: Session, tenant_id: UUID, *, limit: int = 50, offset: int = 0) -> dict:
    orders = db.scalars(
        select(PaymentOrder)
        .where(PaymentOrder.tenant_id == tenant_id)
        .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    order_ids = [order.id for order in orders]
    invoices = {
        row.order_id: row
        for row in db.scalars(select(InvoiceRequest).where(InvoiceRequest.order_id.in_(order_ids)))
    }
    refunds = refunds_for_orders(db, order_ids)
    terms = {
        term.id: term
        for term in db.scalars(
            select(TenantSubscription).where(
                TenantSubscription.tenant_id == tenant_id,
                TenantSubscription.id.in_(
                    [order.subscription_id for order in orders if order.subscription_id]
                ),
            )
        )
    }
    order_rows = [
        {
            "id": order.id,
            "kind": order.kind,
            "provider": order.provider,
            "state": order.state,
            "currency": order.currency,
            "currency_exponent": order.currency_exponent,
            "amount_minor": order.amount_minor,
            "refunded_minor": order.refunded_minor,
            "plan_id": order.plan_id,
            "subscription_id": order.subscription_id,
            "payment_tx_id": order.payment_tx_id,
            "provider_reference": order.provider_reference,
            "paid_at": order.paid_at,
            "created_at": order.created_at,
            "refunds": refunds[order.id],
            "benefit_status": order.pricing_snapshot.get("benefit_status"),
            "starts_at": order.pricing_snapshot.get("starts_at"),
            "price_revision": order.pricing_snapshot.get("revision"),
            "period_start": terms[order.subscription_id].current_period_start
            if order.subscription_id in terms
            else None,
            "period_end": terms[order.subscription_id].current_period_end
            if order.subscription_id in terms
            else None,
            "invoice": _invoice_view(invoices[order.id], order) if order.id in invoices else None,
        }
        for order in orders
    ]
    own_postings = (
        select(BillingLedgerPosting.transaction_id)
        .join(BillingLedgerAccount)
        .where(BillingLedgerAccount.tenant_id == tenant_id)
    )
    txns = db.scalars(
        select(BillingLedgerTransaction)
        .where(
            BillingLedgerTransaction.mode == wallet_mode(),
            BillingLedgerTransaction.id.in_(own_postings),
        )
        .order_by(BillingLedgerTransaction.created_at.desc(), BillingLedgerTransaction.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    postings = defaultdict(list)
    for tx_id, kind, amount in db.execute(
        select(
            BillingLedgerPosting.transaction_id,
            BillingLedgerAccount.kind,
            BillingLedgerPosting.amount_minor,
        )
        .join(BillingLedgerAccount)
        .where(
            BillingLedgerPosting.transaction_id.in_([tx.id for tx in txns]),
            BillingLedgerAccount.tenant_id == tenant_id,
        )
        .order_by(BillingLedgerAccount.kind)
    ):
        postings[tx_id].append({"account_kind": kind, "amount_minor": amount})
    tx_ids = [tx.id for tx in txns]
    exponents = dict(
        db.execute(
            select(PaymentOrder.payment_tx_id, PaymentOrder.currency_exponent).where(
                PaymentOrder.payment_tx_id.in_(tx_ids), PaymentOrder.tenant_id == tenant_id
            )
        ).all()
    )
    exponents.update(
        db.execute(
            select(PaymentRefund.refund_tx_id, PaymentOrder.currency_exponent)
            .join(PaymentOrder, PaymentOrder.id == PaymentRefund.order_id)
            .where(PaymentRefund.refund_tx_id.in_(tx_ids), PaymentOrder.tenant_id == tenant_id)
        ).all()
    )
    ledger = [
        {
            "id": tx.id,
            "kind": tx.kind,
            "reference_id": tx.reference_id,
            "currency": tx.currency,
            "created_at": tx.created_at,
            "mode": tx.mode,
            "postings": postings[tx.id],
            "currency_exponent": exponents.get(
                tx.id,
                tx.metadata_json.get(
                    "currency_exponent", currency_minor_unit_exponent(tx.currency)
                ),
            ),
            "details": {
                key: tx.metadata_json[key]
                for key in (
                    "order_id",
                    "refund_id",
                    "original_transaction_id",
                    "provider_reference",
                    "subscription_id",
                    "plan_id",
                    "usage_record_id",
                    "price_version_id",
                    "resources",
                )
                if tx.metadata_json.get("tenant_id") == str(tenant_id) and key in tx.metadata_json
            },
        }
        for tx in txns
    ]
    balances = dict(
        db.execute(
            select(BillingLedgerAccount.currency, func.sum(BillingLedgerPosting.amount_minor))
            .select_from(BillingLedgerPosting)
            .join(BillingLedgerAccount)
            .join(BillingLedgerTransaction)
            .where(
                BillingLedgerAccount.tenant_id == tenant_id,
                BillingLedgerAccount.kind == "wallet",
                BillingLedgerTransaction.mode == wallet_mode(),
            )
            .group_by(BillingLedgerAccount.currency)
        ).all()
    )
    return {
        "orders": order_rows,
        "ledger": ledger,
        "wallet_balance_minor": balances,
        "mode": wallet_mode(),
        "offset": offset,
        "limit": limit,
    }


def _provider_statement(db: Session, merchant_id: str, start: datetime, end: datetime) -> dict:
    events = db.scalars(
        select(SimulatorRecord)
        .where(
            SimulatorRecord.merchant_id == merchant_id,
            SimulatorRecord.occurred_at >= start,
            SimulatorRecord.occurred_at < end,
            SimulatorRecord.kind.in_(("payment.succeeded", "refund.succeeded")),
        )
        .order_by(SimulatorRecord.event_id)
    )
    grouped = defaultdict(list)
    for event in events:
        kind = event.kind.partition(".")[0]
        ref = str(event.refund_id) if kind == "refund" else str(event.order_id)
        grouped[kind, ref].append(
            {
                "event_id": event.event_id,
                "order_id": str(event.order_id),
                "provider_reference": event.provider_reference,
                "amount_minor": event.amount_minor,
                "currency": event.currency,
                "occurred_at": event.occurred_at.isoformat(),
            }
        )
    return grouped


def _local_row(order: PaymentOrder, refund: PaymentRefund | None = None) -> dict:
    is_refund = refund is not None
    journal = refund.refund_tx_id if is_refund else order.payment_tx_id
    return {
        "order_id": str(order.id),
        "tenant_id": str(order.tenant_id),
        "order_kind": order.kind,
        "provider_reference": refund.provider_reference if is_refund else order.provider_reference,
        "amount_minor": refund.amount_minor if is_refund else order.amount_minor,
        "currency": order.currency,
        "journal_id": str(journal) if journal else None,
        "original_transaction_id": str(order.payment_tx_id) if order.payment_tx_id else None,
        "current_refunded_minor": order.refunded_minor,
        "original_provider_reference": order.provider_reference,
        "mode": "sandbox" if order.provider == "simulator" else "live",
        "benefit_conflict": bool(
            order.pricing_snapshot.get("benefit_status") == "conflict" and order.state != "refunded"
        ),
    }


def _local_statement(db, provider, merchant_id, start, end):
    scope = (PaymentOrder.provider == provider, PaymentOrder.merchant_id == merchant_id)
    rows = {}
    for order in db.scalars(
        select(PaymentOrder).where(
            *scope,
            PaymentOrder.state.in_(SETTLED_ORDERS),
            PaymentOrder.paid_at >= start,
            PaymentOrder.paid_at < end,
        )
    ):
        rows["payment", str(order.id)] = _local_row(order)
    refund_time = (func.coalesce(PaymentRefund.accepted_at, PaymentRefund.refunded_at)
                   if provider == "wechat_native" else PaymentRefund.refunded_at)
    for order, refund in db.execute(
        select(PaymentOrder, PaymentRefund)
        .join(PaymentRefund, PaymentRefund.order_id == PaymentOrder.id)
        .where(
            *scope,
            PaymentRefund.state == "refunded",
            refund_time >= start,
            refund_time < end,
        )
    ):
        rows["refund", str(refund.id)] = _local_row(order, refund)
    involved_orders = {UUID(row["order_id"]) for row in rows.values()}
    refund_totals = dict(
        db.execute(
            select(PaymentRefund.order_id, func.sum(PaymentRefund.amount_minor))
            .where(PaymentRefund.order_id.in_(involved_orders), PaymentRefund.state == "refunded")
            .group_by(PaymentRefund.order_id)
        ).all()
    )
    for row in rows.values():
        row["settled_refund_total_minor"] = refund_totals.get(UUID(row["order_id"]), 0)
    return rows


def _journals(db: Session, local: dict) -> dict:
    ids = [UUID(row["journal_id"]) for row in local.values() if row["journal_id"]]
    result = {}
    for tx, posting, account in db.execute(
        select(BillingLedgerTransaction, BillingLedgerPosting, BillingLedgerAccount)
        .outerjoin(
            BillingLedgerPosting, BillingLedgerPosting.transaction_id == BillingLedgerTransaction.id
        )
        .outerjoin(BillingLedgerAccount, BillingLedgerAccount.id == BillingLedgerPosting.account_id)
        .where(BillingLedgerTransaction.id.in_(ids))
        .order_by(BillingLedgerTransaction.id, BillingLedgerAccount.kind)
    ):
        snapshot = result.setdefault(
            str(tx.id),
            {
                "kind": tx.kind,
                "mode": tx.mode,
                "reference_id": tx.reference_id,
                "currency": tx.currency,
                "original_transaction_id": tx.metadata_json.get("original_transaction_id"),
                "provider_reference": tx.metadata_json.get("provider_reference"),
                "order_id": tx.metadata_json.get("order_id"),
                "postings": [],
            },
        )
        if posting is not None:
            snapshot["postings"].append(
                {
                    "account_kind": account.kind,
                    "amount_minor": posting.amount_minor,
                    "tenant_id": str(account.tenant_id) if account.tenant_id else None,
                    "currency": account.currency,
                }
            )
    return result


def _journal_errors(kind, reference_id, row, journal) -> list[str]:
    if journal is None:
        return ["journal_missing"]
    errors = []
    if (journal["kind"], journal["reference_id"], journal["currency"], journal["mode"]) != (
        kind,
        reference_id,
        row["currency"],
        row["mode"],
    ):
        errors.append("journal_reference_mismatch")
    if journal["order_id"] != row["order_id"] or (
        journal["provider_reference"] != row["provider_reference"]
    ):
        errors.append("journal_evidence_mismatch")
    if kind == "refund" and journal["original_transaction_id"] != row["original_transaction_id"]:
        errors.append("reversal_reference_mismatch")
    postings = journal["postings"]
    if len(postings) != 2 or sum(p["amount_minor"] for p in postings) != 0:
        errors.append("journal_unbalanced")
    target_kind = "wallet" if row["order_kind"] == "topup" else "subscription"
    amount = row["amount_minor"] * (1 if kind == "payment" else -1)
    expected = {target_kind: amount, "clearing": -amount}
    if {p["account_kind"]: p["amount_minor"] for p in postings} != expected or any(
        p["currency"] != row["currency"] or p["tenant_id"] != row["tenant_id"] for p in postings
    ):
        errors.append("journal_posting_mismatch")
    return errors


def _totals():
    return {
        "provider_received_minor": 0,
        "provider_refunded_minor": 0,
        "local_received_minor": 0,
        "local_refunded_minor": 0,
    }


def _known_orders(db, provider, merchant, candidates):
    # Even an unpaid or out-of-period local order can be opened from a channel-only difference.
    order_ids = set()
    for order_id in candidates:
        try:
            order_ids.add(UUID(order_id))
        except (ValueError, TypeError):
            pass
    if not order_ids:
        return set()
    return {
        str(value)
        for value in db.scalars(
            select(PaymentOrder.id).where(
                PaymentOrder.id.in_(order_ids),
                PaymentOrder.provider == provider,
                PaymentOrder.merchant_id == merchant,
            )
        )
    }


def compare_statement(db, provider, merchant, start, end, external):
    """Read orders and journals in the same snapshot. Never post balances or grant benefits."""
    local = _local_statement(db, provider, merchant, start, end)
    owners = defaultdict(set)
    for key, entries in external.items():
        for entry in entries:
            owners[key[0], entry["provider_reference"]].add(key)
    known = _known_orders(
        db, provider, merchant, (e["order_id"] for entries in external.values() for e in entries)
    )
    journals = _journals(db, local)
    totals = defaultdict(_totals)
    differences = []
    matched = []
    for kind, reference_id in sorted(local.keys() | external.keys()):
        index = kind, reference_id
        rows, row = external.get(index, []), local.get(index)
        metric = "received_minor" if kind == "payment" else "refunded_minor"
        for external_row in rows:
            totals[external_row["currency"]]["provider_" + metric] += external_row["amount_minor"]
        errors = []
        if not rows:
            errors.append("provider_entry_missing")
        elif len(rows) > 1 or any(len(owners[kind, e["provider_reference"]]) > 1 for e in rows):
            errors.append("multiple_provider_entries")
        if any(e.get("channel_refund_state", "SUCCESS") != "SUCCESS" for e in rows):
            errors.append("channel_refund_unconfirmed")
        if row is None:
            errors.append("internal_entry_missing")
        else:
            totals[row["currency"]]["local_" + metric] += row["amount_minor"]
            for field in ("amount_minor", "currency", "provider_reference", "order_id"):
                if any(item[field] != row[field] for item in rows):
                    errors.append(field + "_mismatch")
            if any(
                e.get("original_provider_reference", row["original_provider_reference"])
                != row["original_provider_reference"]
                for e in rows
            ):
                errors.append("original_trade_mismatch")
            journal = journals.get(row["journal_id"])
            errors.extend(_journal_errors(kind, reference_id, row, journal))
            row["journal"] = journal
            if row["current_refunded_minor"] != row["settled_refund_total_minor"]:
                errors.append("order_refund_total_mismatch")
            if row["benefit_conflict"] and provider == "simulator":
                errors.append("subscription_benefit_conflict")
        if errors:
            differences.append(
                PaymentDifference(
                    kind=kind,
                    reference_id=reference_id,
                    evidence={
                        "reasons": errors,
                        "provider_rows": rows,
                        "local_rows": [row] if row else [],
                        "order_id": row["order_id"]
                        if row
                        else next((e["order_id"] for e in rows if e["order_id"] in known), None),
                    },
                )
            )
        else:
            matched.append(
                {
                    "kind": kind,
                    "reference_id": reference_id,
                    "order_id": row["order_id"],
                    "provider_reference": row["provider_reference"],
                    "event_id": rows[0]["event_id"],
                    "journal_id": row["journal_id"],
                    "amount_minor": row["amount_minor"],
                    "currency": row["currency"],
                }
            )
    orphans = db.scalars(
        select(BillingLedgerTransaction).where(
            BillingLedgerTransaction.kind.in_(("payment", "refund")),
            BillingLedgerTransaction.mode == ("sandbox" if provider == "simulator" else "live"),
            BillingLedgerTransaction.created_at >= start,
            BillingLedgerTransaction.created_at < end,
            ~select(PaymentOrder.id)
            .where(PaymentOrder.payment_tx_id == BillingLedgerTransaction.id)
            .exists(),
            ~select(PaymentRefund.id)
            .where(PaymentRefund.refund_tx_id == BillingLedgerTransaction.id)
            .exists(),
        )
    )
    for tx in orphans:
        evidence = tx.metadata_json
        try:
            owner = db.get(PaymentOrder, UUID(evidence.get("order_id") or ""))
        except ValueError:
            owner = None
        if owner and (owner.provider != provider or owner.merchant_id != merchant):
            continue
        if (
            not owner
            and provider != "simulator"
            and (evidence.get("provider"), evidence.get("merchant_id")) != (provider, merchant)
        ):
            continue
        differences.append(
            PaymentDifference(
                kind=tx.kind,
                reference_id=tx.reference_id or str(tx.id),
                evidence={
                    "reasons": ["orphan_journal"],
                    "order_id": str(owner.id) if owner else None,
                    "provider_rows": [],
                    "local_rows": [{"journal_id": str(tx.id), "currency": tx.currency}],
                },
            )
        )
    return {
        "source_count": sum(map(len, external.values())),
        "local_count": len(local),
        "totals": dict(totals),
        "matched": matched,
        "difference_count": len(differences),
    }, differences


def reconcile_day(
    db: Session,
    actor_user_id: UUID,
    business_date: date,
    provider="simulator",
    merchant_id: str | None = None,
):
    zone = UTC if provider == "simulator" else BEIJING
    if business_date > datetime.now(zone).date():
        raise _error(422, "invalid_business_date", "对账日期不能晚于渠道当地日期")
    start = datetime.combine(business_date, time.min, tzinfo=zone).astimezone(UTC)
    end = start + timedelta(days=1)
    merchant = ""
    statement_hash = None
    status, message = "verified", ""
    try:
        if provider == "simulator":
            merchant = get_settings().payment_simulator_merchant.strip()
            if not merchant:
                raise _error(
                    409, "simulator_merchant_missing", "需要指定测试商户才能核对其渠道流水"
                )
            if merchant_id and merchant != merchant_id:
                raise StatementError("merchant_unavailable", "当前测试商户与所选商户不符")
            external = _provider_statement(db, merchant, start, end)
        else:
            merchant = os.getenv(
                "SUPERNOVA_WECHAT_MCH_ID"
                if provider == "wechat_native"
                else "SUPERNOVA_ALIPAY_SELLER_ID",
                "",
            ).strip()
            try:
                client = get_payment_provider(provider)
            except HTTPException as exc:
                raise StatementError("not_configured", str(exc.detail)) from None
            merchant = client.merchant_id
            if merchant_id and merchant != merchant_id:
                raise StatementError("merchant_unavailable", "当前渠道凭据未覆盖所选商户")
            statement = fetch_statement(client, business_date)
            external, statement_hash = statement.rows, statement.sha256
        report, differences = compare_statement(db, provider, merchant, start, end, external)
    except StatementError as exc:
        status, message = exc.status, exc.message
        report = {
            "source_count": None,
            "local_count": None,
            "totals": {},
            "difference_count": None,
            "matched": [],
        }
        differences = []
    run = BillingReconciliationRun(
        period_start=start,
        period_end=end,
        created_by_user_id=actor_user_id,
        completed_at=datetime.now(UTC),
        status="needs_review" if differences or status != "verified" else "completed",
        report_json={
            **report,
            "source": SOURCE if provider == "simulator" else LIVE_SOURCE,
            "business_date": business_date.isoformat(),
            "provider": provider,
            "merchant_id": merchant_id or merchant,
            "timezone": str(zone),
            "statement_status": status,
            "statement_message": message,
            "statement_sha256": statement_hash,
        },
    )
    db.add(run)
    db.flush()
    for difference in differences:
        difference.run_id = run.id
    db.add_all(differences)
    db.flush()
    return get_report(db, run.id)


def _summary(run: BillingReconciliationRun) -> dict:
    return {
        key: value for key, value in run.report_json.items() if key not in ("source", "matched")
    } | {"id": run.id, "status": run.status, "created_at": run.created_at}


def list_reports(db: Session, *, limit: int = 50) -> list[dict]:
    runs = db.scalars(
        select(BillingReconciliationRun)
        .where(
            BillingReconciliationRun.report_json["source"].as_string().in_((SOURCE, LIVE_SOURCE))
        )
        .order_by(BillingReconciliationRun.created_at.desc(), BillingReconciliationRun.id.desc())
        .limit(limit)
    )
    return [_summary(run) for run in runs]


def _difference_view(row: PaymentDifference, known=()) -> dict:
    return {
        "id": row.id,
        "kind": row.kind,
        "reference_id": row.reference_id,
        **row.evidence,
        "order_id": row.evidence.get("order_id")
        or next(
            (
                entry["order_id"]
                for entry in row.evidence.get("local_rows", [])
                if entry.get("order_id")
            ),
            None,
        )
        or next(
            (
                entry["order_id"]
                for entry in row.evidence.get("provider_rows", [])
                if entry.get("order_id") in known
            ),
            None,
        ),
        "reviewed_at": row.reviewed_at,
        "reviewed_by_user_id": row.reviewed_by_user_id,
        "review_note": row.review_note,
    }


def get_report(db: Session, run_id: UUID) -> dict:
    run = db.get(BillingReconciliationRun, run_id)
    if run is None or run.report_json.get("source") not in (SOURCE, LIVE_SOURCE):
        raise _error(404, "payment_reconciliation_not_found", "此支付对账记录不存在")
    rows = db.scalars(
        select(PaymentDifference)
        .where(PaymentDifference.run_id == run_id)
        .order_by(PaymentDifference.kind, PaymentDifference.reference_id)
    )
    rows = list(rows)
    missing_ids = (
        entry["order_id"]
        for row in rows
        if not row.evidence.get("order_id")
        for entry in row.evidence.get("provider_rows", [])
        if entry.get("order_id")
    )
    known = _known_orders(
        db, run.report_json["provider"], run.report_json["merchant_id"], missing_ids
    )
    return {
        **_summary(run),
        "matched": run.report_json["matched"],
        "differences": [_difference_view(row, known) for row in rows],
    }


def review_difference(
    db: Session, actor_user_id: UUID, run_id: UUID, difference_id: UUID, note: str
) -> dict:
    note = note.strip()
    if not note or len(note) > 500:
        raise _error(422, "invalid_review_note", "请填写 1 至 500 字的复核说明")
    row = db.scalar(
        select(PaymentDifference)
        .where(PaymentDifference.id == difference_id, PaymentDifference.run_id == run_id)
        .with_for_update()
    )
    if row is None:
        raise _error(404, "difference_not_found", "此对账记录中没有该差异")
    if row.reviewed_at is not None:
        if row.review_note != note or row.reviewed_by_user_id != actor_user_id:
            raise _error(409, "difference_already_reviewed", "此差异已有复核记录")
    else:
        row.reviewed_at = datetime.now(UTC)
        row.reviewed_by_user_id = actor_user_id
        row.review_note = note
        db.flush()
    return _difference_view(row)
