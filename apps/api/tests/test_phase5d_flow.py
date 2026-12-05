"""Run the signed simulator receipt test with pytest -s to print its evidence chain."""

from __future__ import annotations

import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from app.api import gateway
from app.billing.payment_provider import simulate_event
from app.billing.payments import accept_callback, create_order, request_refund
from app.core.config import get_settings
from app.db.session import get_db
from app.main import app, asgi_app
from app.models.billing import (
    BillingLedgerPosting,
    BillingLedgerTransaction,
    BillingRatedItem,
    BillingReservation,
    BillingUsageEvent,
    TenantBillingPolicy,
)
from app.models.identity import Tenant, TenantMembership
from app.models.payments import PaymentEvent, PaymentOrder, PaymentRefund
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import sessionmaker
from test_billing import create_plan
from test_gateway import FakeClient, FakeResponse, create_api_key, create_persona, create_provider
from test_knowledge_index_migration import migrated_schema
from test_metering_postgres import postgres_session_factory
from test_platform_rbac import _assign_role, _headers, _register, _seed_role, rbac_environment

sqlite_client = rbac_environment
pg_sessions = postgres_session_factory
pg_old_schema = migrated_schema
WEBHOOK = "/billing/payments/simulator/webhook"
RUNS = "/admin/billing/payment-reconciliations"
SIMULATOR_SECRET = "acceptance-simulator-ephemeral-test-secret"


@pytest.fixture(autouse=True)
def enable_test_merchant(monkeypatch):
    monkeypatch.setenv("SUPERNOVA_ENVIRONMENT", "test")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_ENABLED", "true")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_SECRET", SIMULATOR_SECRET)
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_MERCHANT", "test-merchant")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def postgres_client(pg_old_schema):
    engine, config = pg_old_schema
    command.upgrade(config, "head")
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)

    def get_test_db():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = get_test_db
    try:
        with TestClient(asgi_app) as client:
            yield client, sessions
    finally:
        app.dependency_overrides.pop(get_db)


def ok(response):
    assert response.is_success, response.text
    return response.json()


def purchase(client, customer, key, **payload):
    return client.post(
        "/billing/orders",
        headers={**_headers(customer), "Idempotency-Key": key},
        json=payload,
    )


def refund_request(client, customer, order_id, key, amount):
    return client.post(
        f"/billing/orders/{order_id}/refunds",
        headers={**_headers(customer), "Idempotency-Key": key},
        json={"amount_minor": amount},
    )


def provider_event(sessions, order_id, kind, refund_id=None, *, occurred_at=None):
    with sessions() as db:
        order = db.get(PaymentOrder, UUID(order_id))
        refund = db.get(PaymentRefund, UUID(refund_id)) if refund_id else None
        event = simulate_event(db, order, kind=kind, refund=refund, occurred_at=occurred_at)
        db.commit()  # Provider has published this movement even if the webhook never arrives.
        return event


def notify(client, raw, signature):
    return client.post(
        WEBHOOK, content=raw,
        headers={"X-Payment-Signature": signature, "Content-Type": "application/json"},
    )


def finance_user(client, sessions):
    finance = _register(client, "finance@example.com")
    with sessions() as db:
        role = _seed_role(
            db, code="finance_test", name="Finance",
            permissions=("platform.billing.read", "platform.billing.manage"),
        )
        _assign_role(db, user_id=UUID(finance["user"]["id"]), role=role)
    return finance


def reconcile(client, finance, occurred_at):
    business_date = datetime.fromisoformat(occurred_at).astimezone(UTC).date()
    return client.post(RUNS, headers=_headers(finance), json={"business_date": str(business_date)})


def buy_and_use_plan(client, sessions, finance, customer, monkeypatch):
    plan = create_plan(client, finance)
    order = ok(purchase(client, customer, "buy-plan", kind="purchase", plan_id=plan["id"]))
    order_path = f"/billing/orders/{order['id']}"
    payment_notice = provider_event(sessions, order["id"], "payment.succeeded")
    assert ok(client.get(order_path, headers=_headers(customer)))["state"] == "pending"
    paid = ok(client.post(order_path + "/query", headers=_headers(customer)))
    assert paid["state"] == "paid"
    now = datetime.now(UTC)
    overlapping_grant = client.post(
        f"/admin/billing/tenants/{customer['tenant']['id']}/subscription",
        headers=_headers(finance),
        json={"plan_id": plan["id"], "current_period_start": now.isoformat(),
              "current_period_end": (now + timedelta(days=30)).isoformat()},
    )
    assert overlapping_grant.status_code == 409
    ok(notify(client, *payment_notice))  # Webhook delivered after lookup has settled the order.
    payment = json.loads(payment_notice[0])
    assert payment["provider_reference"] == paid["provider_reference"]
    entitlement = ok(client.get("/billing/entitlements", headers=_headers(customer)))
    subscription_id = entitlement["subscription"]["id"]
    assert subscription_id == paid["subscription_id"]
    assert entitlement["subscription"]["plan_id"] == plan["id"]

    provider = create_provider(client, customer)
    persona = create_persona(client, customer, provider["id"])
    key = create_api_key(client, customer)
    monkeypatch.setattr(gateway, "_validate_provider_target", lambda _url: None)
    monkeypatch.setattr(FakeClient, "calls", [])
    monkeypatch.setattr(FakeClient, "response", FakeResponse({
        "id": "completion-test", "model": "deepseek-flash",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
    }))
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    for _ in range(2):
        response = ok(client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "receipt-byok"},
            json={"model": persona["slug"], "messages": [{"role": "user", "content": "hello"}]},
        ))
        assert response["usage"]["total_tokens"] == 11
    assert len(FakeClient.calls) == 1
    with sessions() as db:
        reservation = db.scalars(select(BillingReservation).where(
            BillingReservation.subscription_id == UUID(subscription_id),
        )).one()
        events = db.execute(select(BillingUsageEvent, BillingRatedItem).join(
            BillingRatedItem, BillingRatedItem.usage_event_id == BillingUsageEvent.id,
        ).where(BillingUsageEvent.reservation_id == reservation.id)).all()
        assert events
        assert all(item.amount_minor_decimal == 0 for _, item in events)
        usage = {
            "reservation": str(reservation.id), "usage_record": str(reservation.usage_record_id),
            "rated_event_ids": [str(event.id) for event, _ in events],
            "source": "byok", "total_tokens": 11, "token_charge_minor": 0,
        }
    return paid, payment, usage


@pytest.mark.parametrize("database", ["sqlite_client", "postgres_client"])
def test_simulator_receipt_chain(database, request, monkeypatch):
    client, sessions = request.getfixturevalue(database)
    finance = finance_user(client, sessions)
    customer = _register(client, "buyer@example.com")
    paid, payment, usage = buy_and_use_plan(client, sessions, finance, customer, monkeypatch)
    headers = _headers(customer)
    order_id = paid["id"]
    assert paid["amount_minor"] == 9900
    invoice = ok(client.post(
        "/billing/invoices", headers=headers,
        json={"order_id": order_id, "title": "Simulator Customer"},
    ))
    refunds = []
    for amount, expected_state in ((3300, "partially_refunded"), (6600, "refunded")):
        key = f"refund-{amount}"
        refund = ok(refund_request(client, customer, order_id, key, amount))
        assert ok(refund_request(client, customer, order_id, key, amount))["id"] == refund["id"]
        ok(client.post(
            f"/admin/billing/orders/{order_id}/refunds/{refund['id']}",
            headers=_headers(finance), json={"action": "approve"},
        ))
        message = provider_event(
            sessions, order_id, "refund.succeeded", refund["id"],
            occurred_at=datetime.fromisoformat(payment["occurred_at"]),
        )
        ok(notify(client, *message))
        ok(notify(client, *message))
        order = ok(client.get(f"/billing/orders/{order_id}", headers=headers))
        assert order["state"] == expected_state
        subscription = ok(client.get("/billing/subscription", headers=headers))
        if expected_state == "partially_refunded":
            assert subscription["id"] == paid["subscription_id"]
        else:
            assert subscription is None
        refunds.append(json.loads(message[0]))
    statement = ok(client.get("/billing/statement", headers=headers))
    item, = [entry for entry in statement["orders"] if entry["id"] == order_id]
    assert item["refunded_minor"] == item["amount_minor"] == 9900
    assert len(item["refunds"]) == 2
    assert {entry["provider_reference"] for entry in item["refunds"]} == {
        event["provider_reference"] for event in refunds
    }
    transaction_ids = [item["payment_tx_id"], *(r["refund_tx_id"] for r in item["refunds"])]
    assert len(set(transaction_ids)) == 3
    journal = {}
    with sessions() as db:
        for tx_id in transaction_ids:
            tx = db.get(BillingLedgerTransaction, UUID(tx_id))
            assert tx.mode == "sandbox"
            if tx.kind == "refund":
                assert tx.metadata_json["original_transaction_id"] == item["payment_tx_id"]
            postings = list(db.scalars(select(BillingLedgerPosting.amount_minor).where(
                BillingLedgerPosting.transaction_id == tx.id,
            )))
            assert len(postings) == 2 and sum(postings) == 0
            journal[tx_id] = sorted(postings)
    assert sorted(max(entries) for entries in journal.values()) == [3300, 6600, 9900]
    run = ok(reconcile(client, finance, payment["occurred_at"]))
    assert run["status"] == "completed" and run["differences"] == []
    assert run["source_count"] == run["local_count"] == 3
    totals = run["totals"]["CNY"]
    assert totals["provider_received_minor"] == totals["local_received_minor"] == 9900
    assert totals["provider_refunded_minor"] == totals["local_refunded_minor"] == 9900
    balance = ok(client.get("/billing/policy", headers=headers))["balance_minor"]
    assert balance == 0
    assert ok(client.get("/billing/ledger", headers=headers)) == []  # Phase 5C shadow view.
    print("PHASE5D_RECEIPT", json.dumps({
        "channel": "simulator", "database": database.removesuffix("_client"),
        "business_date": run["business_date"], "order": order_id,
        "payment_event": payment["event_id"], "payment_reference": paid["provider_reference"],
        "subscription": paid["subscription_id"], "plan_version": paid["plan_id"],
        "usage": usage, "wallet_balance_minor": balance, "invoice_request": invoice["id"],
        "refunds": [{
            "id": event["refund_id"], "event": event["event_id"],
            "reference": event["provider_reference"], "minor": event["amount_minor"],
        } for event in refunds],
        "payment_tx": item["payment_tx_id"], "refund_txs": [
            {"refund": r["id"], "tx": r["refund_tx_id"]} for r in item["refunds"]
        ],
        "postings": journal, "reconciliation": run["id"], "totals": totals,
        "differences": run["differences"],
    }, sort_keys=True))


def test_callback_replay_validates_business_fields_and_never_regresses_paid_state(sqlite_client):
    client, sessions = sqlite_client
    owner = _register(client, "owner@example.com")
    other = _register(client, "other@example.com")
    order = ok(purchase(client, owner, "topup-1", kind="topup", amount_minor=1000))
    replay = ok(purchase(client, owner, "topup-1", kind="topup", amount_minor=1000))
    assert replay["id"] == order["id"]
    assert purchase(client, owner, "topup-1", kind="topup", amount_minor=1001).status_code == 409
    foreign = ok(purchase(client, other, "topup-1", kind="topup", amount_minor=1000))
    assert foreign["id"] != order["id"]
    path = f"/billing/orders/{order['id']}"
    assert client.get(path, headers=_headers(other)).status_code == 404
    assert client.post(path + "/query", headers=_headers(other)).status_code == 404
    assert refund_request(client, other, order["id"], "foreign", 1).status_code == 404

    raw, signature = provider_event(sessions, order["id"], "payment.succeeded")
    assert 400 <= notify(client, raw, "0" * 64).status_code < 500
    valid = json.loads(raw)
    for field, wrong_value in [
        ("merchant_id", "another-merchant"), ("currency", "USD"),
        ("amount_minor", 1001), ("order_id", str(uuid4())),
    ]:
        modified = json.dumps({**valid, field: wrong_value}).encode()
        signed = hmac.digest(SIMULATOR_SECRET.encode(), modified, "sha256").hex()
        assert 400 <= notify(client, modified, signed).status_code < 500
    assert ok(client.get(path, headers=_headers(owner)))["state"] == "pending"
    ok(notify(client, raw, signature))
    ok(notify(client, raw, signature))
    delayed = provider_event(sessions, order["id"], "payment.failed")
    ok(notify(client, *delayed))
    assert ok(client.get(path, headers=_headers(owner)))["state"] == "paid"
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 1000
    assert ok(client.get("/billing/policy", headers=_headers(other)))["balance_minor"] == 0
    foreign_statement = ok(client.get("/billing/statement", headers=_headers(other)))
    assert order["id"] not in json.dumps(foreign_statement)

    assert purchase(client, owner, "too-small", kind="topup", amount_minor=999).status_code == 422
    declined = ok(purchase(client, owner, "declined", kind="topup", amount_minor=1500))
    ok(notify(client, *provider_event(sessions, declined["id"], "payment.failed")))
    state = ok(client.get(f"/billing/orders/{declined['id']}", headers=_headers(owner)))
    assert state["state"] == "failed" and state["payment_tx_id"] is None
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 1000


def test_day_end_finds_undelivered_payment_and_review_retains_original_evidence(sqlite_client):
    client, sessions = sqlite_client
    owner = _register(client, "day-end@example.com")
    finance = finance_user(client, sessions)
    order = ok(purchase(client, owner, "unmatched-topup", kind="topup", amount_minor=1850))
    notice = provider_event(sessions, order["id"], "payment.succeeded")
    occurred_at = json.loads(notice[0])["occurred_at"]
    assert reconcile(client, owner, occurred_at).status_code == 403
    initial = ok(reconcile(client, finance, occurred_at))
    assert initial["status"] == "needs_review"
    assert initial["source_count"] == 1 and initial["local_count"] == 0
    finding, = initial["differences"]
    assert finding["provider_rows"] and not finding["local_rows"]
    path = f"{RUNS}/{initial['id']}"
    review = f"{path}/differences/{finding['id']}/review"
    assert client.get(path, headers=_headers(owner)).status_code == 403
    denied = client.post(review, headers=_headers(owner), json={"note": "wrong role"})
    assert denied.status_code == 403
    ok(client.post(review, headers=_headers(finance), json={"note": "Confirmed delayed webhook"}))
    first = ok(client.get(path, headers=_headers(finance)))
    assert first["differences"][0]["review_note"] == "Confirmed delayed webhook"
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 0
    ok(notify(client, *notice))
    fixed = ok(reconcile(client, finance, occurred_at))
    assert fixed["status"] == "completed" and fixed["differences"] == []
    assert fixed["source_count"] == fixed["local_count"] == 1
    assert ok(client.get(path, headers=_headers(finance)))["differences"][0]["provider_rows"]


def test_member_cannot_order_and_caller_cannot_choose_tenant(sqlite_client):
    client, sessions = sqlite_client
    customer = _register(client, "member@example.com")
    other = _register(client, "cross-tenant@example.com")
    invalid = purchase(
        client, customer, "override", kind="topup", amount_minor=300,
        tenant_id=other["tenant"]["id"],
    )
    assert invalid.status_code == 422
    with sessions() as db:
        membership = db.scalars(select(TenantMembership).where(
            TenantMembership.user_id == UUID(customer["user"]["id"]),
        )).one()
        membership.role = "member"
        db.commit()
    denied = purchase(client, customer, "forbidden", kind="topup", amount_minor=300)
    assert denied.status_code == 403
    assert ok(client.get("/billing/orders", headers=_headers(other))) == []


def test_postgres_callback_and_refund_races(pg_sessions):
    tenant_id = uuid4()
    with pg_sessions() as db:
        db.add(Tenant(id=tenant_id, name="Payment concurrency", status="active"))
        db.flush()
        db.add(TenantBillingPolicy(tenant_id=tenant_id, currency="CNY"))
        db.flush()
        order = create_order(
            db, tenant_id, kind="topup", idempotency_key="race-order", amount_minor=1000,
        )
        db.commit()
        order_id = order.id
        notice = simulate_event(db, order, kind="payment.succeeded")
        db.commit()
    callback_barrier = Barrier(2)

    def deliver(_i):
        with pg_sessions() as db:
            callback_barrier.wait(timeout=10)
            accept_callback(db, *notice)
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(deliver, range(2)))
    refund_barrier = Barrier(2)

    def reserve_refund(i):
        with pg_sessions() as db:
            refund_barrier.wait(timeout=10)
            try:
                refund = request_refund(
                    db, tenant_id, order_id, amount_minor=600, idempotency_key=f"refund-{i}",
                )
                db.commit()
                return refund.id
            except HTTPException as error:
                assert error.status_code == 409
                return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(reserve_refund, range(2)))
    assert sum(result is not None for result in results) == 1
    with pg_sessions() as db:
        assert db.scalar(select(func.count()).select_from(BillingLedgerTransaction)) == 1
        assert db.scalar(select(func.count()).select_from(BillingLedgerPosting)) == 2
        assert db.scalar(select(func.count()).select_from(PaymentRefund)) == 1


def test_callback_retry_recovers_from_partial_journal_failure(sqlite_client):
    client, sessions = sqlite_client
    owner = _register(client, "retry-customer@example.com")
    order = ok(purchase(client, owner, "retry-topup", kind="topup", amount_minor=1055))
    notice = provider_event(sessions, order["id"], "payment.succeeded")

    def fail_posting(_mapper, _connection, _target):
        raise RuntimeError("Simulated posting write failure")

    event.listen(BillingLedgerPosting, "before_insert", fail_posting)
    try:
        assert notify(client, *notice).status_code == 500
    finally:
        event.remove(BillingLedgerPosting, "before_insert", fail_posting)
    with sessions() as db:
        for model in (PaymentEvent, BillingLedgerTransaction, BillingLedgerPosting):
            assert db.scalar(select(func.count()).select_from(model)) == 0
        assert db.get(PaymentOrder, UUID(order["id"])).state == "pending"
    ok(notify(client, *notice))
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 1055


def test_pause_preserves_orders_and_resume_posts_once(sqlite_client, monkeypatch):
    client, sessions = sqlite_client
    owner = _register(client, "paused@example.com")
    order = ok(purchase(client, owner, "pause-topup", kind="topup", amount_minor=1240))
    notice = provider_event(sessions, order["id"], "payment.succeeded")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_ENABLED", "false")
    get_settings.cache_clear()
    assert notify(client, *notice).status_code == 503
    assert purchase(client, owner, "new-topup", kind="topup", amount_minor=50).status_code == 503
    status = ok(client.get(f"/billing/orders/{order['id']}", headers=_headers(owner)))
    assert status["state"] == "pending" and status["payment_tx_id"] is None
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_ENABLED", "true")
    get_settings.cache_clear()
    ok(notify(client, *notice))
    ok(notify(client, *notice))
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 1240


def test_platform_order_records_permissions_filters_and_creator(sqlite_client):
    client, sessions = sqlite_client
    first = _register(client, "first-order@example.com")
    other = _register(client, "second-order@example.com")
    endpoint = "/admin/billing/orders"
    assert client.get(endpoint, headers=_headers(first)).status_code == 403
    orders = [
        ok(purchase(client, customer, "topup", kind="topup", amount_minor=1000))
        for customer in (first, other)
    ]
    finance = finance_user(client, sessions)
    hdr = _headers(finance)
    result = ok(client.get(endpoint, headers=hdr, params={"limit": 1}))
    assert result["total"] == 2 and len(result["items"]) == 1
    assert result["items"][0]["buyer"] is None and result["items"][0]["tenant_name"] is None
    second = ok(client.get(endpoint, headers=hdr, params={"limit": 1, "offset": 1}))
    assert second["items"][0]["id"] != result["items"][0]["id"]
    assert not ok(client.get(endpoint, headers=hdr, params={"provider": "alipay_page"}))["items"]
    assert not ok(client.get(endpoint, headers=hdr, params={"state": "paid"}))["items"]
    with sessions() as db:
        role = _seed_role(db, code="directory_test", name="Directory",
                          permissions=("platform.users.read", "platform.tenants.read"))
        _assign_role(db, user_id=UUID(finance["user"]["id"]), role=role)
    found = ok(client.get(endpoint, headers=hdr, params={"q": orders[0]["id"]}))
    assert found["total"] == 1
    row = found["items"][0]
    assert row["buyer"]["email"] == "first-order@example.com"
    assert row["tenant_id"] == first["tenant"]["id"] and row["tenant_name"]
    assert row["provider"] == "simulator" and row["amount_minor"] == 1000
    assert "pricing_snapshot" not in row and "merchant_id" not in row
