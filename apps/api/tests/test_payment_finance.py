from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.billing.finance import (
    get_report,
    list_reports,
    reconcile_day,
    request_invoice,
    review_difference,
    tenant_statement,
)
from app.billing.payment_provider import simulate_event
from app.billing.payments import accept_callback, create_order, request_refund
from app.billing.refund_workflow import review
from app.core.config import get_settings
from app.db.base import Base
from app.models.billing import BillingLedgerPosting, BillingLedgerTransaction, TenantBillingPolicy
from app.models.identity import Tenant, User
from app.models.payments import SimulatorRecord
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session


@pytest.fixture
def workspace(monkeypatch):
    monkeypatch.setenv("SUPERNOVA_ENVIRONMENT", "test")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_ENABLED", "true")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_SECRET", "finance-test-ephemeral-secret-12345")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_MERCHANT", "finance-integration")
    get_settings.cache_clear()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            tenant = Tenant(name="report tenant")
            actor = User(email="reviewer@example.com", display_name="reviewer", password_hash="-")
            db.add_all([tenant, actor])
            db.flush()
            db.add(TenantBillingPolicy(tenant_id=tenant.id, currency="CNY"))
            db.commit()
            yield db, tenant.id, actor.id
    finally:
        engine.dispose()
        get_settings.cache_clear()


def _settled_order(db, tenant_id, moment):
    order = create_order(db, tenant_id, kind="topup", idempotency_key="topup", amount_minor=1400)
    accept_callback(db, *simulate_event(db, order, kind="payment.succeeded", occurred_at=moment))
    db.commit()
    return order


def test_detects_balanced_but_incorrect_postings_against_an_independent_statement(workspace):
    db, tenant_id, actor = workspace
    moment = datetime(2026, 1, 2, 22, tzinfo=UTC)
    order = _settled_order(db, tenant_id, moment)
    postings = db.scalars(
        select(BillingLedgerPosting).where(
            BillingLedgerPosting.transaction_id == order.payment_tx_id
        )
    ).all()
    for posting in postings:
        posting.amount_minor *= -1
    event = db.scalars(select(SimulatorRecord).where(
        SimulatorRecord.order_id == order.id, SimulatorRecord.kind == "payment.succeeded"
    )).one()
    event.amount_minor = 1399
    db.commit()

    original = reconcile_day(db, actor, moment.date())
    assert original["totals"]["CNY"]["provider_received_minor"] == 1399
    (difference,) = original["differences"]
    assert set(difference["reasons"]) == {"amount_minor_mismatch", "journal_posting_mismatch"}
    review_difference(db, actor, original["id"], difference["id"], "核对模拟器账单及钱包分录")
    with pytest.raises(HTTPException) as conflict:
        review_difference(db, actor, original["id"], difference["id"], "改写说明")
    assert conflict.value.status_code == 409
    for posting in postings:
        posting.amount_minor *= -1
    event.amount_minor = 1400
    db.commit()
    clean = reconcile_day(db, actor, moment.date())
    assert clean["differences"] == []
    assert clean["matched"][0]["journal_id"] == str(order.payment_tx_id)
    assert (
        get_report(db, original["id"])["differences"][0]["provider_rows"][0]["amount_minor"] == 1399
    )
    assert len(list_reports(db)) == 2


def test_refund_on_next_utc_day_keeps_original_receipt_and_invoice_snapshot(workspace):
    db, tenant_id, actor = workspace
    paid = datetime(2026, 3, 1, 23, 59, tzinfo=UTC)
    order = _settled_order(db, tenant_id, paid)
    invoice = request_invoice(db, tenant_id, actor, order.id, title="测试商户")
    assert request_invoice(db, tenant_id, actor, order.id, title="测试商户")["id"] == invoice["id"]
    with pytest.raises(HTTPException) as denied:
        request_invoice(db, uuid4(), actor, order.id, title="外部商户")
    assert denied.value.status_code == 404

    refund = request_refund(db, tenant_id, order.id, amount_minor=125, idempotency_key="partial")
    review(db, order, refund, "approve", actor)
    db.flush()
    refunded = paid + timedelta(minutes=1)
    accept_callback(
        db, *simulate_event(db, order, kind="refund.succeeded", refund=refund, occurred_at=refunded)
    )
    db.commit()
    today, tomorrow = (reconcile_day(db, actor, stamp.date()) for stamp in (paid, refunded))
    assert [d["source_count"] for d in (today, tomorrow)] == [1, 1]
    assert [d["differences"] for d in (today, tomorrow)] == [[], []]
    assert today["totals"]["CNY"]["provider_refunded_minor"] == 0
    assert tomorrow["totals"]["CNY"]["provider_received_minor"] == 0
    assert tomorrow["matched"][0]["reference_id"] == str(refund.id)

    tx = db.get(BillingLedgerTransaction, refund.refund_tx_id)
    tx.metadata_json = {**tx.metadata_json, "original_transaction_id": str(uuid4())}
    db.commit()
    (difference,) = reconcile_day(db, actor, refunded.date())["differences"]
    assert difference["reasons"] == ["reversal_reference_mismatch"]
    statement = tenant_statement(db, tenant_id)
    assert statement["wallet_balance_minor"] == {"CNY": 1275}
    current = statement["orders"][0]["invoice"]
    assert (current["status"], current["amount_minor"], current["current_net_minor"]) == (
        "refund_review",
        1400,
        1275,
    )
    assert not tenant_statement(db, uuid4())["ledger"]
