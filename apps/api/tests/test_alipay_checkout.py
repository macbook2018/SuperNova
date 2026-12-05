from uuid import UUID

import pytest
from app.billing import alipay_checkout
from app.billing.alipay_wire import AlipayPagePay
from app.core.config import get_settings
from test_alipay_wire import APP, SELLER, keys, notice, private_pem, public_pem, signed_body
from test_phase5d_flow import _headers, _register, ok, purchase
from test_platform_rbac import rbac_environment

workspace = rbac_environment
merchant_keys = keys


@pytest.fixture
def merchant(monkeypatch, merchant_keys):
    private, platform = merchant_keys
    wire = AlipayPagePay(APP, SELLER, private_pem(private), public_pem(platform),
                         environment="production")
    monkeypatch.setenv("SUPERNOVA_ALIPAY_PAGE_ENABLED", "true")
    monkeypatch.setenv("SUPERNOVA_ALIPAY_ENVIRONMENT", "production")
    monkeypatch.setenv("SUPERNOVA_ALIPAY_NOTIFY_URL", "https://example.test/alipay")
    monkeypatch.setattr(alipay_checkout, "alipay_check", lambda env: wire)
    get_settings.cache_clear()
    yield platform
    get_settings.cache_clear()


def test_alipay_checkout_requires_signed_amount_and_credits_once(workspace, merchant):
    client, _ = workspace
    owner = _register(client, "buyer-ali@example.com")
    other = _register(client, "other-ali@example.com")
    order = ok(purchase(client, owner, "ali-1", kind="topup", amount_minor=1000,
                        channel="alipay_page"))
    path = f"/billing/orders/{order['id']}/alipay-page"
    assert client.post(path, headers=_headers(other)).status_code == 404
    assert ok(client.post(path, headers=_headers(owner)))["checkout_url"].startswith(
        "https://openapi.alipay.com/gateway.do?"
    )
    params = notice(out_trade_no=UUID(order["id"]).hex, total_amount="10.00")
    cb = "/billing/payments/alipay/notify"
    assert client.post(cb, content=signed_body({**params, "total_amount": "1.00"}, merchant)
                       ).status_code == 400
    raw = signed_body(params, merchant)
    assert client.post(cb, content=raw + b"x").status_code == 400
    for _ in range(2):
        response = client.post(cb, content=raw)
        assert response.status_code == 200 and response.text == "success"
    assert ok(client.get("/billing/policy", headers=_headers(owner)))["balance_minor"] == 1000
