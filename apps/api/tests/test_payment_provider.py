import hmac
import json

import pytest
from app.billing.payment_journal import wallet_balance_minor
from app.billing.payment_provider import simulate_event
from app.billing.payments import accept_callback, create_order, query_order, request_refund
from app.billing.refund_workflow import review
from app.core.config import get_settings
from app.models.billing import BillingLedgerTransaction
from app.models.identity import Tenant
from app.models.payments import PaymentOrder
from fastapi import HTTPException
from sqlalchemy import func, select
from test_payment_finance import workspace

merchant = workspace


def test_provider_retains_original_instruction_after_local_order_corruption(merchant):
    db, tenant, _ = merchant
    order = create_order(db, tenant, kind="topup", idempotency_key="buy", amount_minor=4000)
    db.commit()
    order.amount_minor = 9900  # Inject a local discrepancy after the merchant accepted checkout.
    db.commit()
    body, _ = simulate_event(db, order, kind="payment.succeeded")
    db.commit()
    assert json.loads(body)["amount_minor"] == 4000
    with pytest.raises(HTTPException) as mismatch:
        query_order(db, tenant, order.id)
    assert mismatch.value.status_code == 409
    assert order.state == "pending" and wallet_balance_minor(db, tenant, "CNY") == 0


def test_provider_transfer_reference_cannot_credit_two_tenants(merchant):
    db, tenant, _ = merchant
    order = create_order(db, tenant, kind="topup", idempotency_key="buy", amount_minor=4000)
    accept_callback(db, *simulate_event(db, order, kind="payment.succeeded"))
    second = Tenant(name="Other")
    db.add(second)
    db.flush()
    other = create_order(db, second.id, kind="topup", idempotency_key="buy", amount_minor=4000)
    body, _ = simulate_event(db, other, kind="payment.succeeded")
    other_id = other.id
    db.commit()
    collision = json.dumps({**json.loads(body), "provider_reference": order.provider_reference})
    signed = hmac.digest(
        get_settings().payment_simulator_secret.encode(), collision.encode(), "sha256"
    ).hex()
    with pytest.raises(HTTPException) as conflict:
        accept_callback(db, collision.encode(), signed)
    assert conflict.value.status_code == 409
    assert db.get(PaymentOrder, other_id).state == "pending"
    assert wallet_balance_minor(db, tenant, "CNY") == 4000
    assert wallet_balance_minor(db, second.id, "CNY") == 0
    assert db.scalar(select(func.count()).select_from(BillingLedgerTransaction)) == 1


def test_late_refund_confirmation_respects_funds_reserved_by_new_request(merchant):
    db, tenant, actor = merchant
    order = create_order(db, tenant, kind="topup", idempotency_key="buy", amount_minor=10000)
    accept_callback(db, *simulate_event(db, order, kind="payment.succeeded"))
    first = request_refund(db, tenant, order.id, amount_minor=7000, idempotency_key="first")
    review(db, order, first, "approve", actor)
    db.flush()
    accept_callback(db, *simulate_event(db, order, kind="refund.failed", refund=first))
    second = request_refund(db, tenant, order.id, amount_minor=5000, idempotency_key="second")
    review(db, order, second, "approve", actor)
    db.flush()
    delayed = simulate_event(db, order, kind="refund.succeeded", refund=first)
    db.commit()
    with pytest.raises(HTTPException) as conflict:
        accept_callback(db, *delayed)
    assert conflict.value.status_code == 409
    assert order.refunded_minor == 0 and wallet_balance_minor(db, tenant, "CNY") == 10000
    simulate_event(db, order, kind="refund.failed", refund=second)
    db.commit()  # Lost callback: recover both outstanding outcomes in one lookup.
    query_order(db, tenant, order.id)
    db.commit()
    assert order.refunded_minor == 7000 and wallet_balance_minor(db, tenant, "CNY") == 3000
