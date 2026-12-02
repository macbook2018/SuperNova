from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from app.billing import wechat_native
from app.billing.payment_journal import post_transaction, wallet_balance_minor
from app.billing.wechat_native import NativeProvider
from app.core.config import get_settings
from app.models.billing import BillingLedgerTransaction
from sqlalchemy import func, select
from test_phase5d_flow import _headers, _register, ok, purchase
from test_platform_rbac import rbac_environment
from test_wechat_wire import URL, envelope, materials, payment, signed

workspace = rbac_environment
wire_keys = materials
CALLBACK = "/billing/payments/wechat-native/notify"


@pytest.fixture
def merchant(monkeypatch, wire_keys):
    wire, _, platform, key = wire_keys
    monkeypatch.setenv("SUPERNOVA_WECHAT_NATIVE_ENABLED", "true")
    monkeypatch.setenv("SUPERNOVA_WECHAT_NATIVE_NOTIFY_URL", URL)
    get_settings.cache_clear()
    monkeypatch.setattr(wechat_native, "wechat_check", lambda _env: wire)
    captured = []

    def reply(request):
        captured.append(request)
        body, headers = signed(platform, {"code_url": "weixin://wxpay/bizpayurl?pr=sample"})
        return httpx.Response(200, content=body, headers=headers)

    real_client = httpx.Client
    transport = httpx.MockTransport(reply)
    monkeypatch.setattr(
        wechat_native,
        "httpx",
        SimpleNamespace(
            Client=lambda **opts: real_client(transport=transport, **opts),
            HTTPError=httpx.HTTPError,
        ),
    )
    yield platform, key, captured
    get_settings.cache_clear()


def test_native_checkout_and_verified_credit(workspace, merchant):
    client, sessions = workspace
    platform, key, captured = merchant
    customer = _register(client, "native@example.com")
    other = _register(client, "another@example.com")
    order = ok(purchase(client, customer, "topup", kind="topup", amount_minor=1000))
    order_id = UUID(order["id"])
    checkout = f"/billing/orders/{order_id}/wechat-native"
    assert client.post(checkout, headers=_headers(other)).status_code == 404
    qr = ok(client.post(checkout, headers=_headers(customer)))
    assert qr["qr_image"].startswith("data:image/svg+xml") and qr["amount_minor"] == 1000
    assert qr == ok(client.post(checkout, headers=_headers(customer)))
    assert len(captured) == 1 and captured[0].url.host == "api.mch.weixin.qq.com"
    data = {**payment(), "out_trade_no": order_id.hex, "amount": {"total": 1000, "currency": "CNY"}}
    body, headers = signed(platform, envelope(key, "TRANSACTION.SUCCESS", data))
    assert client.post(CALLBACK, content=body + b" ", headers=headers).status_code == 400
    wrong, sig = signed(
        platform,
        envelope(
            key,
            "TRANSACTION.SUCCESS",
            {
                **data,
                "amount": {"total": 999, "currency": "CNY"},
            },
        ),
    )
    assert client.post(CALLBACK, content=wrong, headers=sig).status_code == 400
    for _ in range(2):
        assert client.post(CALLBACK, content=body, headers=headers).status_code == 204
    with sessions() as db:
        tenant_id = UUID(customer["tenant"]["id"])
        assert wallet_balance_minor(db, tenant_id, "CNY", "live") == 1000
        assert wallet_balance_minor(db, tenant_id, "CNY") == 0
        post_transaction(
            db,
            tenant_id=tenant_id,
            currency="CNY",
            kind="payment",
            reference_id=str(uuid4()),
            idempotency_key="test-funds",
            positive_account="wallet",
            negative_account="clearing",
            amount_minor=9999,
        )
        db.commit()
    policy = ok(client.get("/billing/policy", headers=_headers(customer)))
    assert policy["balance_minor"] == 1000 and not policy["simulator_enabled"]


def test_query_success_and_late_callback_credit_once(workspace, merchant, monkeypatch):
    client, sessions = workspace
    platform, key, _ = merchant
    customer = _register(client, "query@example.com")
    order = ok(purchase(client, customer, "missed", kind="topup", amount_minor=1500))
    txn = {
        **payment(),
        "out_trade_no": UUID(order["id"]).hex,
        "amount": {"total": 1500, "currency": "CNY"},
    }
    monkeypatch.setattr(NativeProvider, "_send", lambda self, request: txn)
    result = ok(client.post(f"/billing/orders/{order['id']}/query", headers=_headers(customer)))
    assert result["state"] == "paid"
    body, headers = signed(platform, envelope(key, "TRANSACTION.SUCCESS", txn))
    assert client.post(CALLBACK, content=body, headers=headers).status_code == 204
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(BillingLedgerTransaction)) == 1
        assert wallet_balance_minor(db, UUID(customer["tenant"]["id"]), "CNY", "live") == 1500
