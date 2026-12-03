import json
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from alembic import command
from app.models.billing import BillingPlan, TenantSubscription
from app.models.identity import Tenant
from app.models.payments import PaymentOrder
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session
from test_alipay_checkout import merchant as alipay_merchant_fixture
from test_alipay_wire import keys, notice, signed_body
from test_commercial_overage import plan
from test_knowledge_index_migration import migrated_schema
from test_phase5d_flow import _headers, _register, ok, purchase
from test_platform_rbac import rbac_environment
from test_wechat_native_checkout import CALLBACK
from test_wechat_native_checkout import merchant as wechat_merchant_fixture
from test_wechat_wire import envelope, materials, payment, signed

workspace = rbac_environment
alipay_merchant = alipay_merchant_fixture
wechat_merchant = wechat_merchant_fixture
merchant_keys = keys
wire_keys = materials
pg_schema = migrated_schema


@pytest.mark.parametrize("first_paid", ["alipay_page", "wechat_native"])
def test_pending_orders_have_independent_checkouts_and_share_one_term(
    workspace, alipay_merchant, wechat_merchant, first_paid,
):
    client, sessions = workspace
    owner = _register(client, "checkout@example.com")
    headers = _headers(owner)
    with sessions() as db:
        tier = plan(8900)
        db.add(tier)
        db.commit()
        payload = {"kind": "purchase", "plan_id": str(tier.id)}

    ali = ok(purchase(client, owner, "ali", **payload, channel="alipay_page"))["id"]
    wx = ok(purchase(client, owner, "wx", **payload, channel="wechat_native"))["id"]
    assert wx != ali
    assert ok(purchase(client, owner, "wx", **payload, channel="wechat_native"))["id"] == wx
    assert purchase(client, owner, "ali", **payload, channel="wechat_native").status_code == 409
    rows = ok(client.get("/billing/statement", headers=headers))["orders"]
    assert {(r["id"], r["provider"], r["state"], r["amount_minor"]) for r in rows} == {
        (ali, "alipay_page", "pending", 8900), (wx, "wechat_native", "pending", 8900),
    }
    ali_path = f"/billing/orders/{ali}/alipay-page"
    wx_path = f"/billing/orders/{wx}/wechat-native"
    checkout = ok(client.post(ali_path, headers=headers))
    biz = json.loads(parse_qs(urlsplit(checkout["checkout_url"]).query)["biz_content"][0])
    assert biz["out_trade_no"] == UUID(ali).hex
    qr = ok(client.post(wx_path, headers=headers))
    assert qr["order_id"] == wx and qr["qr_image"].startswith("data:image/svg+xml")
    platform, key, requests = wechat_merchant
    assert json.loads(requests[0].content)["out_trade_no"] == UUID(wx).hex

    alipay_body = signed_body(notice(out_trade_no=UUID(ali).hex, total_amount="89.00"),
                             alipay_merchant)
    data = {**payment(), "out_trade_no": UUID(wx).hex, "amount": {"total": 8900, "currency": "CNY"}}
    wx_body, wx_headers = signed(platform, envelope(key, "TRANSACTION.SUCCESS", data))
    notifications = {
        "alipay_page": ("/billing/payments/alipay/notify", alipay_body, {}),
        "wechat_native": (CALLBACK, wx_body, wx_headers),
    }
    second = "wechat_native" if first_paid == "alipay_page" else "alipay_page"
    for provider in (first_paid, second):
        path, body, signature = notifications[provider]
        for _ in range(2):
            assert client.post(path, content=body, headers=signature).is_success
        if provider == first_paid:
            other_checkout = wx_path if second == "wechat_native" else ali_path
            assert client.post(other_checkout, headers=headers).status_code == 409
    rows = ok(client.get("/billing/statement", headers=headers))["orders"]
    by_provider = {r["provider"]: r for r in rows}
    assert all(r["state"] == "paid" for r in rows)
    assert len({r["payment_tx_id"] for r in rows}) == 2
    assert by_provider[first_paid]["benefit_status"] == "applied"
    assert by_provider[second]["benefit_status"] == "conflict"
    assert by_provider[second]["subscription_id"] is None
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(TenantSubscription)) == 1


def test_migration_preserves_old_checkout_and_guards_downgrade(pg_schema):
    engine, config = pg_schema
    before = "0027_live_wallet_mode"
    after = "0028_parallel_pending_orders"

    def pending(tenant_id, plan_id, provider):
        return PaymentOrder(
            tenant_id=tenant_id, plan_id=plan_id, kind="purchase", provider=provider,
            merchant_id="test", idempotency_key=provider, amount_minor=8900, currency="CNY",
            currency_exponent=2, pricing_snapshot={"revision": 1},
        )

    command.upgrade(config, before)
    with Session(engine) as db:
        tenant = Tenant(name="Billing migration")
        db.add(tenant)
        db.flush()
        tenant_id = tenant.id
        plan_id = db.scalars(
            select(BillingPlan.id).where(BillingPlan.code == "ai-standard-month")
        ).one()

        old = pending(tenant_id, plan_id, "alipay_page")
        db.add(old)
        db.flush()
        old_id = old.id
        db.commit()
    command.upgrade(config, after)
    with Session(engine) as db:
        old = db.get(PaymentOrder, old_id)
        assert (old.state, old.amount_minor) == ("pending", 8900)
        assert old.pricing_snapshot == {"revision": 1}
        new = pending(tenant_id, plan_id, "wechat_native")
        db.add(new)
        db.flush()
        new_id = new.id
        db.commit()
    with pytest.raises(RuntimeError, match="Multiple pending subscription orders"):
        command.downgrade(config, before)
    with Session(engine) as db:
        assert db.get(PaymentOrder, old_id).state == db.get(PaymentOrder, new_id).state == "pending"
        db.get(PaymentOrder, new_id).state = "failed"
        db.commit()
    command.downgrade(config, before)
    indexes = inspect(engine).get_indexes("billing_payment_orders")
    assert any(index["name"] == "uq_payment_pending_plan" and index["unique"] for index in indexes)
