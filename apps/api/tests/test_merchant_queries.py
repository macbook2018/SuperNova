"""Ephemeral direct merchants. All gateway responses are signed locally."""

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import pytest
from app.billing import alipay_checkout
from app.db.session import get_db
from app.main import app, asgi_app
from app.models.billing import BillingAuditEvent, BillingLedgerTransaction, TenantSubscription
from app.models.payments import PaymentOrder
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_alipay_checkout import merchant as alipay_fixture
from test_alipay_wire import APP, TRADE, keys, notice, signed_body
from test_commercial_overage import plan
from test_metering_postgres import postgres_session_factory
from test_phase5d_flow import _headers, _register, finance_user, ok, purchase
from test_platform_rbac import rbac_environment
from test_wechat_native_checkout import CALLBACK
from test_wechat_native_checkout import merchant as wechat_fixture
from test_wechat_wire import envelope, materials, payment, signed

workspace = rbac_environment
alipay_merchant = alipay_fixture
wechat_merchant = wechat_fixture
merchant_keys = keys
wire_keys = materials
pg_sessions = postgres_session_factory


@pytest.fixture
def pg_api(pg_sessions):
    def database():
        with pg_sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database
    try:
        with TestClient(asgi_app) as client:
            yield client, pg_sessions
    finally:
        app.dependency_overrides.pop(get_db)


NOTIFY = "/billing/payments/alipay/notify"


def response(method, values, key, *, tamper=False):
    node = json.dumps(values, separators=(", ", ": "), ensure_ascii=False).encode()
    signature = key.sign(node, padding.PKCS1v15(), hashes.SHA256())
    return httpx.Response(
        200,
        content=b'{"'
        + method.replace(".", "_").encode()
        + b'_response":'
        + (node + b" " if tamper else node)
        + b',"sign":"'
        + base64.b64encode(signature if not tamper else b"bad")
        + b'"}',
    )


def transport(monkeypatch, handler):
    monkeypatch.setattr(
        alipay_checkout,
        "httpx",
        SimpleNamespace(
            Client=lambda **opts: httpx.Client(transport=httpx.MockTransport(handler), **opts),
            HTTPError=httpx.HTTPError,
            TimeoutException=httpx.TimeoutException,
        ),
    )


def successful(order, **updates):
    return dict(
        {
            "code": "10000",
            "out_trade_no": UUID(order["id"]).hex,
            "trade_no": TRADE,
            "trade_status": "TRADE_SUCCESS",
            "total_amount": "10.00",
            "send_pay_date": "2026-12-01 20:15:12",
        },
        **updates,
    )


def test_query_failure_states_do_not_post_and_delayed_signed_notice_is_idempotent(
    workspace, alipay_merchant, merchant_keys, monkeypatch
):
    client, sessions = workspace
    owner = _register(client, "late@example.com")
    other = _register(client, "other@example.com")
    order = ok(
        purchase(client, owner, "late", kind="topup", amount_minor=1000, channel="alipay_page")
    )
    path = "/billing/orders/" + order["id"] + "/query"
    assert client.post(path, headers=_headers(other)).status_code == 404

    def run(reply):
        def handle(req):
            fields = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            assert fields["app_id"] == APP and fields["method"] == "alipay.trade.query"
            assert json.loads(fields["biz_content"]) == {"out_trade_no": UUID(order["id"]).hex}
            sig = base64.b64decode(fields.pop("sign"))
            fields["charset"] = req.url.params["charset"]
            merchant_keys[0].public_key().verify(
                sig,
                "&".join(f"{k}={fields[k]}" for k in sorted(fields)).encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            if reply == "timeout":
                raise httpx.ReadTimeout("controlled timeout")
            return response(
                fields["method"],
                successful(order) if reply == "tamper" else reply,
                alipay_merchant,
                tamper=reply == "tamper",
            )

        transport(monkeypatch, handle)
        return client.post(path, headers=_headers(owner))

    for reply, code, message in [
        ("tamper", 502, "验签"),
        ("timeout", 504, "超时"),
        (successful(order, total_amount="9.99"), 502, "金额"),
        (successful(order, seller_id="2088000000001111"), 502, "商户"),
        (successful(order, app_id="other"), 502, "商户"),
        (successful(order, out_trade_no="other"), 502, "订单号"),
        (successful(order, trade_no=""), 502, "交易流水"),
        ({"code": "40006", "sub_code": "isv.insufficient-user-permissions"}, 502, "尚未确认"),
    ]:
        result = run(reply)
        assert result.status_code == code and message in result.json()["detail"]
    assert ok(run(successful(order, trade_status="WAIT_BUYER_PAY")))["query_status"] == "waiting"
    assert ok(run({"code": "40004", "sub_code": "ACQ.TRADE_NOT_EXIST"}))["state"] == "pending"
    assert (
        ok(run(successful(order, trade_status="TRADE_CLOSED")))["query_status"] == "closed_review"
    )
    closed = ok(run(successful(order, trade_status="TRADE_CLOSED", send_pay_date=None)))
    assert (closed["query_status"], closed["state"]) == ("closed", "failed")
    with sessions() as db:
        assert db.scalar(select(func.count(BillingLedgerTransaction.id))) == 0
    paid = ok(run(successful(order, send_pay_date=None)))
    raw = signed_body(
        notice(out_trade_no=UUID(order["id"]).hex, total_amount="10.00"), alipay_merchant
    )
    for _ in range(2):
        assert client.post(NOTIFY, content=raw).text == "success"
    later = notice(out_trade_no=UUID(order["id"]).hex, total_amount="10.00")
    later.pop("gmt_payment")
    later["notify_time"] = "2026-12-03 10:00:00"
    assert client.post(NOTIFY, content=signed_body(later, alipay_merchant)).text == "success"
    with sessions() as db:
        stored = db.get(PaymentOrder, UUID(order["id"]))
        assert stored.paid_at.date().isoformat() == "2026-12-01"
        assert "alipay_query_time_estimated" not in stored.pricing_snapshot
    assert ok(run("timeout"))["payment_tx_id"] == paid["payment_tx_id"]
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 1000


def test_query_and_notification_race_credits_and_grants_once(pg_api, alipay_merchant, monkeypatch):
    client, sessions = pg_api
    owner = _register(client, "race@example.com")
    with sessions() as db:
        tier = plan(1000)
        db.add(tier)
        db.commit()
        pid = str(tier.id)
    order = ok(purchase(client, owner, "race", kind="purchase", plan_id=pid, channel="alipay_page"))
    raw = signed_body(
        notice(out_trade_no=UUID(order["id"]).hex, total_amount="10.00"), alipay_merchant
    )
    transport(
        monkeypatch, lambda req: response("alipay.trade.query", successful(order), alipay_merchant)
    )
    gate = Barrier(2)

    def deliver(is_query):
        gate.wait(timeout=8)
        return (
            client.post("/billing/orders/" + order["id"] + "/query", headers=_headers(owner))
            if is_query
            else client.post(NOTIFY, content=raw)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert [item.status_code for item in pool.map(deliver, (True, False))] == [200, 200]
    assert client.post(NOTIFY, content=raw).text == "success"
    with sessions() as db:
        assert db.scalar(select(func.count(BillingLedgerTransaction.id))) == 1
        assert (
            db.scalar(
                select(func.count(TenantSubscription.id)).where(
                    TenantSubscription.tenant_id == UUID(owner["tenant"]["id"])
                )
            )
            == 1
        )


def test_two_channels_paid_conflict_review_partial_and_full_refund(
    workspace, alipay_merchant, wechat_merchant, monkeypatch
):
    client, sessions = workspace
    buyer = _register(client, "both@example.com")
    staff = finance_user(client, sessions)
    with sessions() as db:
        tier = plan(1000)
        db.add(tier)
        db.commit()
        pid = str(tier.id)
    wx, ali = [
        ok(purchase(client, buyer, channel, kind="purchase", plan_id=pid, channel=channel))
        for channel in ("wechat_native", "alipay_page")
    ]
    wxkey, aes, _ = wechat_merchant
    payload = {
        **payment(),
        "out_trade_no": UUID(wx["id"]).hex,
        "amount": {"total": 1000, "currency": "CNY"},
    }
    raw, headers = signed(wxkey, envelope(aes, "TRANSACTION.SUCCESS", payload))
    assert client.post(CALLBACK, content=raw, headers=headers).status_code == 204
    amounts = {}

    def handle(req):
        fields = parse_qs(req.content.decode())
        method = fields["method"][0]
        biz = json.loads(fields["biz_content"][0])
        reply = successful(ali)
        if "refund" in method:
            rid = biz["out_request_no"]
            if "refund_amount" in biz:
                amounts[rid] = biz["refund_amount"]
            reply.update(
                out_request_no=rid,
                refund_amount=amounts[rid],
                refund_status="REFUND_SUCCESS",
                gmt_refund_pay="2026-12-02 12:00:00",
            )
        return response(method, reply, alipay_merchant)

    transport(monkeypatch, handle)
    assert (
        ok(client.post("/billing/orders/" + ali["id"] + "/query", headers=_headers(buyer)))["state"]
        == "paid"
    )
    notice_data = signed_body(
        notice(out_trade_no=UUID(ali["id"]).hex, total_amount="10.00"), alipay_merchant
    )
    assert client.post(NOTIFY, content=notice_data).text == "success"

    def orders(benefit):
        return ok(
            client.get(
                "/admin/billing/orders", params={"benefit": benefit}, headers=_headers(staff)
            )
        )["items"]

    assert [r["id"] for r in orders("granted")] == [wx["id"]]
    assert [r["id"] for r in orders("pending")] == [ali["id"]]
    with sessions() as db:
        losing = db.get(PaymentOrder, UUID(ali["id"]))
        # Earlier records with audit evidence only must be visible as well.
        losing.pricing_snapshot = {
            k: v for k, v in losing.pricing_snapshot.items() if k != "benefit_status"
        }
        db.commit()
    assert orders("pending")[0]["benefit_status"] == "conflict_pending"
    original = orders("granted")[0]["subscription_id"]
    path = "/admin/billing/orders/" + ali["id"] + "/refunds"
    for value, label in [(350, "conflict_partial"), (650, "conflict_refunded")]:
        refund = ok(
            client.post(
                path,
                headers={**_headers(staff), "Idempotency-Key": "return-" + str(value)},
                json={"amount_minor": value, "reason": "权益周期冲突"},
            )
        )
        result = ok(
            client.post(path + "/" + refund["id"], headers=_headers(staff), json={"action": "sync"})
        )
        assert result["state"] == "refunded" and result["refund_tx_id"]
        assert orders(label)[0]["id"] == ali["id"]
    assert not orders("pending")
    assert orders("granted")[0]["subscription_id"] == original
    assert (
        ok(client.get("/billing/entitlements", headers=_headers(buyer)))["subscription"]["id"]
        == original
    )
    with sessions() as db:
        assert (
            db.scalar(
                select(func.count(BillingAuditEvent.id)).where(
                    BillingAuditEvent.action == "paid_term_conflict"
                )
            )
            == 1
        )
        receipts = db.scalars(
            select(BillingLedgerTransaction).where(BillingLedgerTransaction.kind == "payment")
        ).all()
        assert {tx.reference_id for tx in receipts} == {wx["id"], ali["id"]}
        assert len({tx.metadata_json["provider_reference"] for tx in receipts}) == 2
