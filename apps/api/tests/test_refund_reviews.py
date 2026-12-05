import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from app.billing import alipay_checkout, wechat_native
from app.billing.payment_journal import wallet_balance_minor
from app.billing.refund_workflow import recover_due
from app.models.billing import BillingLedgerTransaction, TenantSubscription
from app.models.identity import Tenant, TenantMembership
from app.models.payments import PaymentOrder, PaymentRefund
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session
from test_alipay_checkout import merchant as alipay_fixture
from test_alipay_wire import TRADE, keys, notice, signed_body
from test_commercial_overage import plan
from test_knowledge_index_migration import migrated_schema
from test_phase5d_flow import _headers, _register, finance_user, ok, purchase
from test_platform_rbac import _assign_role, _seed_role, rbac_environment
from test_wechat_native_checkout import CALLBACK
from test_wechat_native_checkout import merchant as wechat_fixture
from test_wechat_wire import envelope, materials, payment, refund, signed

workspace = rbac_environment
alipay_merchant = alipay_fixture
wechat_merchant = wechat_fixture
merchant_keys = keys
wire_keys = materials
pg_schema = migrated_schema


def test_review_migration_preserves_existing_refunds_and_guards_history(pg_schema):
    engine, config = pg_schema
    before = "0028_parallel_pending_orders"
    command.upgrade(config, before)
    legacy = uuid4()
    with Session(engine) as db:
        tenant = Tenant(name="Refund migration")
        db.add(tenant)
        db.flush()
        order = PaymentOrder(
            tenant_id=tenant.id,
            kind="topup",
            idempotency_key="historical-payment",
            state="partially_refunded",
            amount_minor=1000,
            refunded_minor=200,
            currency="CNY",
            currency_exponent=2,
            pricing_snapshot={},
            provider="wechat_native",
            merchant_id="migration-fixture",
        )
        db.add(order)
        db.flush()
        db.execute(
            text(
                "INSERT INTO billing_payment_refunds "
                "(id,order_id,idempotency_key,amount_minor,state,provider_reference) "
                "VALUES (:id,:oid,'historical-refund',200,'refunded','prior-transfer')"
            ),
            {"id": legacy, "oid": order.id},
        )
        oid = order.id
        db.commit()
    command.upgrade(config, "0029_refund_reviews")
    with Session(engine) as db:
        old = db.get(PaymentRefund, legacy)
        assert (old.amount_minor, old.state, old.provider_reference, old.reviewed_at) == (
            200,
            "refunded",
            "prior-transfer",
            None,
        )
        new = PaymentRefund(
            order_id=oid, idempotency_key="new", amount_minor=100, state="requested"
        )
        db.add(new)
        db.flush()
        rid = new.id
        db.commit()
    with pytest.raises(RuntimeError, match="Refund applications"):
        command.downgrade(config, before)
    with Session(engine) as db:
        assert db.get(PaymentRefund, rid).state == "requested"
        db.delete(db.get(PaymentRefund, rid))
        db.commit()
    command.downgrade(config, before)
    assert "reviewed_at" not in {
        c["name"] for c in inspect(engine).get_columns("billing_payment_refunds")
    }
    with engine.connect() as conn:
        assert (
            conn.scalar(text("SELECT provider_reference FROM billing_payment_refunds"))
            == "prior-transfer"
        )


def test_directory_membership_dates_and_visibility(workspace):
    client, sessions = workspace
    reader = _register(client, "directory@example.com")
    limited = _register(client, "limited@example.com")
    users = {
        name: _register(client, name + "@example.com")
        for name in ("prepaid", "trial", "expired", "future", "none")
    }
    now = datetime.now(UTC).replace(microsecond=0)
    with sessions() as db:
        for user, code, perms in (
            (reader, "directory_billing", ("platform.users.read", "platform.billing.read")),
            (limited, "directory_only", ("platform.users.read",)),
        ):
            role = _seed_role(db, code=code, name=code, permissions=perms)
            _assign_role(db, user_id=UUID(user["user"]["id"]), role=role)
        tier = plan(8900)
        other = Tenant(name="Other workspace")
        db.add_all([tier, other])
        db.flush()
        db.add(TenantMembership(user_id=UUID(users["prepaid"]["user"]["id"]), tenant_id=other.id))

        def term(tenant_id, status, start, end):
            db.add(
                TenantSubscription(
                    tenant_id=tenant_id,
                    plan_id=tier.id,
                    status=status,
                    current_period_start=now + timedelta(days=start),
                    current_period_end=now + timedelta(days=end),
                )
            )

        term(other.id, "active", -5, 2)
        for who, state, start, until in [
            ("prepaid", "wechat_paid", -20, 10),
            ("prepaid", "alipay_paid", 10, 40),
            ("prepaid", "alipay_paid", 75, 105),
            ("trial", "trialing", -1, 4),
            ("expired", "wechat_paid", -60, -30),
            ("future", "alipay_paid", 2, 32),
            ("none", "refunded", -2, 28),
        ]:
            term(UUID(users[who]["tenant"]["id"]), state, start, until)
        db.commit()
    found = {
        row["email"]: row
        for row in ok(client.get("/admin/platform/users", headers=_headers(reader)))["items"]
    }
    for who, expected, days in [
        ("prepaid", "active", 40),
        ("trial", "trialing", 4),
        ("expired", "expired", -30),
        ("future", "scheduled", 32),
        ("none", "none", None),
    ]:
        record = found[who + "@example.com"]
        assert record["tenant_count"] is None and record["membership"]["state"] == expected
        expiry = record["membership"]["expires_at"]
        assert (datetime.fromisoformat(expiry) if expiry else None) == (
            now + timedelta(days=days) if days is not None else None
        )
    limited_rows = ok(client.get("/admin/platform/users", headers=_headers(limited)))["items"]
    assert all(row["membership"] is None for row in limited_rows)


def use_transport(monkeypatch, module, respond):
    monkeypatch.setattr(
        module,
        "httpx",
        SimpleNamespace(
            Client=lambda **opts: httpx.Client(transport=httpx.MockTransport(respond), **opts),
            HTTPError=httpx.HTTPError,
        ),
    )


def test_wechat_customer_review_callback_and_live_wallet(workspace, wechat_merchant, monkeypatch):
    client, sessions = workspace
    platform, key, _ = wechat_merchant
    owner = _register(client, "wx-refund@example.com")
    staff = finance_user(client, sessions)
    outsider = _register(client, "different@example.com")
    oid = ok(purchase(client, owner, "topup", kind="topup", amount_minor=1000))["id"]
    oid_hex = UUID(oid).hex
    pay = {**payment(), "out_trade_no": oid_hex, "amount": {"total": 1000, "currency": "CNY"}}
    body, signature = signed(platform, envelope(key, "TRANSACTION.SUCCESS", pay))
    assert client.post(CALLBACK, content=body, headers=signature).status_code == 204
    path = f"/billing/orders/{oid}/refunds"
    payload = {"amount_minor": 600, "reason": "客户申请"}
    hdr = {**_headers(owner), "Idempotency-Key": "refund-1"}
    application = ok(client.post(path, headers=hdr, json=payload))
    assert (application["state"], application["origin"]) == ("requested", "customer")
    assert ok(client.post(path, headers=hdr, json=payload))["id"] == application["id"]
    assert (
        client.post(
            path, headers={**_headers(outsider), "Idempotency-Key": "other"}, json=payload
        ).status_code
        == 404
    )
    assert (
        client.post(path, headers={**hdr, "Idempotency-Key": "over"}, json=payload).status_code
        == 409
    )
    assert (
        ok(client.get("/billing/policy", headers=_headers(owner)))["pending_refunds_minor"] == 600
    )
    listing = ok(
        client.get("/admin/billing/orders?refund_state=requested", headers=_headers(staff))
    )
    assert listing["total"] == 1 and listing["items"][0]["refunds"][0]["reason"] == "客户申请"
    rid = application["id"]
    manage = "/admin" + path + "/" + rid
    received = []
    response = {
        **refund(),
        "out_trade_no": oid_hex,
        "out_refund_no": UUID(rid).hex,
        "amount": {"total": 1000, "refund": 600, "currency": "CNY"},
    }

    def reply(req):
        received.append(json.loads(req.content))
        raw, sig = signed(platform, {**response, "status": "PROCESSING"})
        return httpx.Response(200, headers=sig, content=raw)

    use_transport(monkeypatch, wechat_native, reply)
    assert (
        client.post(manage, headers=_headers(owner), json={"action": "approve"}).status_code == 403
    )
    for _ in range(2):
        assert (
            ok(client.post(manage, headers=_headers(staff), json={"action": "approve"}))["state"]
            == "pending"
        )
    assert len(received) == 1 and received[0]["out_refund_no"] == UUID(rid).hex
    assert received[0]["notify_url"].startswith("https://")
    assert (
        client.post(
            manage, headers=_headers(staff), json={"action": "reject", "note": "too late"}
        ).status_code
        == 409
    )
    bad = {**response, "amount": {"total": 1000, "refund": 601}}
    raw, sig = signed(platform, envelope(key, "REFUND.SUCCESS", bad))
    assert client.post(CALLBACK, content=raw, headers=sig).status_code == 400
    abnormal = {**response, "refund_status": "ABNORMAL"}
    raw, sig = signed(platform, envelope(key, "REFUND.ABNORMAL", abnormal))
    assert client.post(CALLBACK, content=raw, headers=sig).status_code == 204
    with sessions() as db:
        item = db.get(PaymentRefund, UUID(rid))
        assert item.state == "pending" and "退款异常" in item.channel_message
    raw, sig = signed(platform, envelope(key, "REFUND.SUCCESS", response))
    for _ in range(2):
        assert client.post(CALLBACK, content=raw, headers=sig).status_code == 204
    rows = ok(client.get("/billing/statement", headers=_headers(owner)))["orders"]
    assert (rows[0]["state"], rows[0]["refunded_minor"], rows[0]["refunds"][0]["state"]) == (
        "partially_refunded",
        600,
        "refunded",
    )
    with sessions() as db:
        tenant_id = UUID(owner["tenant"]["id"])
        assert wallet_balance_minor(db, tenant_id, "CNY", "live") == 400
        assert wallet_balance_minor(db, tenant_id, "CNY", "sandbox") == 0
        assert (
            db.scalar(
                select(func.count())
                .select_from(BillingLedgerTransaction)
                .where(BillingLedgerTransaction.kind == "refund")
            )
            == 1
        )


def test_wechat_timeout_reuses_refund_number_and_releases_only_on_closed(
    workspace,
    wechat_merchant,
    monkeypatch,
):
    client, sessions = workspace
    platform, key, _ = wechat_merchant
    owner = _register(client, "wx-timeout@example.com")
    staff = finance_user(client, sessions)
    oid = ok(purchase(client, owner, "topup", kind="topup", amount_minor=1000))["id"]
    pay = {**payment(), "out_trade_no": UUID(oid).hex, "amount": {"total": 1000, "currency": "CNY"}}
    raw, sig = signed(platform, envelope(key, "TRANSACTION.SUCCESS", pay))
    assert client.post(CALLBACK, content=raw, headers=sig).status_code == 204
    sent = []

    def reply(req):
        reference = json.loads(req.content)["out_refund_no"]
        sent.append(reference)
        if len(sent) == 1:
            raise httpx.ReadTimeout("response lost after acceptance")
        result = {
            **refund(),
            "out_trade_no": UUID(oid).hex,
            "out_refund_no": reference,
            "amount": {"total": 1000, "refund": 1000, "currency": "CNY"},
            "status": "CLOSED",
            "create_time": pay["success_time"],
        }
        raw, sig = signed(platform, result)
        return httpx.Response(200, headers=sig, content=raw)

    use_transport(monkeypatch, wechat_native, reply)
    path = f"/admin/billing/orders/{oid}/refunds"
    hdr = {**_headers(staff), "Idempotency-Key": "merchant-refund"}
    item = ok(client.post(path, headers=hdr, json={"amount_minor": 1000}))
    rid = UUID(item["id"])
    assert item["state"] == "pending" and item["refund_tx_id"] is None
    assert (
        ok(client.get("/billing/policy", headers=_headers(owner)))["pending_refunds_minor"] == 1000
    )
    with sessions() as db:
        db.get(PaymentRefund, rid).next_check_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    recover_due(sessions)
    recover_due(sessions)
    assert sent == [rid.hex, rid.hex]
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["pending_refunds_minor"] == 0
    with sessions() as db:
        item = db.get(PaymentRefund, rid)
        assert item.state == "failed" and item.refund_tx_id is None
        assert wallet_balance_minor(db, UUID(owner["tenant"]["id"]), "CNY", "live") == 1000


def test_alipay_rejection_direct_refund_recovery_and_subscription(
    workspace, alipay_merchant, monkeypatch
):
    client, sessions = workspace
    owner = _register(client, "ali-refund@example.com")
    staff = finance_user(client, sessions)
    with sessions() as db:
        tier = plan(8900)
        db.add(tier)
        db.commit()
        plan_id = str(tier.id)
    oid = ok(
        purchase(client, owner, "buy", kind="purchase", plan_id=plan_id, channel="alipay_page")
    )["id"]
    oid_hex = UUID(oid).hex
    raw = signed_body(notice(out_trade_no=oid_hex, total_amount="89.00"), alipay_merchant)
    assert client.post("/billing/payments/alipay/notify", content=raw).text == "success"
    path = f"/billing/orders/{oid}/refunds"
    admin_path = "/admin" + path
    payload = {"amount_minor": 8900}
    request = ok(
        client.post(path, headers={**_headers(owner), "Idempotency-Key": "ask"}, json=payload)
    )
    review_path = admin_path + "/" + request["id"]
    assert (
        client.post(review_path, headers=_headers(staff), json={"action": "reject"}).status_code
        == 422
    )
    rejected = ok(
        client.post(
            review_path, headers=_headers(staff), json={"action": "reject", "note": "重复申请"}
        )
    )
    assert rejected["state"] == "rejected" and rejected["review_note"] == "重复申请"
    assert (
        client.post(review_path, headers=_headers(staff), json={"action": "approve"}).status_code
        == 409
    )
    calls = []
    tamper = True

    def respond(req):
        fields = parse_qs(req.content.decode())
        method = fields["method"][0]
        data = json.loads(fields["biz_content"][0])
        calls.append((method, data["out_request_no"]))
        assert data["out_trade_no"] == oid_hex
        result = {"code": "10000", "out_trade_no": oid_hex, "trade_no": TRADE}
        if method == "alipay.trade.refund":
            assert data["refund_amount"] == "89.00"
            result.update(fund_change="Y", refund_fee="89.00")
        else:
            result.update(
                out_request_no=data["out_request_no"],
                total_amount="89.00",
                refund_amount="89.00",
                refund_status="REFUND_SUCCESS",
            )
        signed_json = json.dumps(result, ensure_ascii=False, indent=1)
        signature = alipay_merchant.sign(signed_json.encode(), padding.PKCS1v15(), hashes.SHA256())
        if tamper and method.endswith(".query"):
            signed_json = signed_json.replace("89.00", "88.00")
        envelope = (
            '{"sign":'
            + json.dumps(base64.b64encode(signature).decode())
            + ', "'
            + method.replace(".", "_")
            + '_response": '
            + signed_json
            + "}"
        )
        return httpx.Response(200, content=envelope.encode())

    use_transport(monkeypatch, alipay_checkout, respond)
    auth = {**_headers(staff), "Idempotency-Key": "one-direct-refund"}
    result = ok(client.post(admin_path, headers=auth, json=payload))
    rid = result["id"]
    assert (result["state"], result["origin"], len(calls)) == ("pending", "platform", 1)
    assert ok(client.post(admin_path, headers=auth, json=payload))["id"] == rid and len(calls) == 1
    query_path = admin_path + "/" + rid
    waiting = ok(client.post(query_path, headers=_headers(staff), json={"action": "sync"}))
    assert waiting["state"] == "pending" and waiting["refund_tx_id"] is None
    tamper = False
    with sessions() as db:
        db.get(PaymentRefund, UUID(rid)).next_check_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    recover_due(sessions)
    recover_due(sessions)
    assert (
        ok(client.post(query_path, headers=_headers(staff), json={"action": "sync"}))["state"]
        == "refunded"
    )
    assert {key for _, key in calls} == {UUID(rid).hex} and len(calls) == 3
    assert ok(client.get("/billing/subscription", headers=_headers(owner))) is None
    with sessions() as db:
        assert db.scalar(select(TenantSubscription.status)) == "refunded"
        ledger = db.scalars(
            select(BillingLedgerTransaction).where(BillingLedgerTransaction.kind == "refund")
        ).one()
        assert ledger.mode == "live" and ledger.reference_id == rid
    assert (
        client.post(
            f"/admin/billing/orders/{uuid4()}/refunds/{rid}",
            headers=_headers(staff),
            json={"action": "sync"},
        ).status_code
        == 404
    )
