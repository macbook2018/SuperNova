from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.billing.commercial import (
    apply_subscription_payment,
    apply_subscription_refund,
    cancel_subscription,
    held_wallet_minor,
    quote_subscription,
    set_overage_policy,
)
from app.billing.entitlements import get_current_subscription
from app.billing.metering import (
    finalize_gateway_request,
    release_unknown_reservation,
    reserve_gateway_request,
    settle_unknown_reservation_with_usage,
)
from app.billing.payment_journal import post_transaction, wallet_balance_minor
from app.core.config import get_settings
from app.db.base import Base
from app.models.billing import (
    BillingLedgerTransaction,
    BillingPlan,
    BillingPlanEntitlement,
    BillingReservation,
    PlatformModel,
    PlatformModelPrice,
    TenantBillingPolicy,
    TenantSubscription,
)
from app.models.identity import Tenant, User
from app.models.usage import UsageRecord
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from test_metering_postgres import postgres_session_factory

pg_sessions = postgres_session_factory


@pytest.fixture(autouse=True)
def enable_sandbox(monkeypatch):
    monkeypatch.setenv("SUPERNOVA_ENVIRONMENT", "test")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_ENABLED", "true")
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_MERCHANT", "test-merchant")
    monkeypatch.setenv(
        "SUPERNOVA_PAYMENT_SIMULATOR_SECRET", "temporary-merchant-key-in-test-fixture"
    )
    monkeypatch.setenv("SUPERNOVA_BILLING_SANDBOX_OVERAGE_ENABLED", "true")
    monkeypatch.setenv("SUPERNOVA_BILLING_SANDBOX_OVERAGE_EFFECTIVE_AT", "2020-01-01T00:00:00Z")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        yield session
    engine.dispose()


def plan(price, code="starter"):
    return BillingPlan(
        code=code,
        revision=1,
        name=code,
        status="active",
        billing_interval="month",
        currency="CNY",
        subscription_price_minor=price,
    )


def setup_tenant(db, *, wallet=10, cap=10, rate=2, included=0, legacy=False):
    tenant = Tenant(name="Phase 5D")
    actor = User(email="ledger@example.test", display_name="tester", password_hash="test")
    tier = plan(1000)
    db.add_all([tenant, actor, tier])
    db.flush()
    if not legacy:
        db.add(TenantBillingPolicy(tenant_id=tenant.id))
    codes = [
        "api_requests",
        "platform_model_requests",
        "platform_input_tokens",
        "platform_output_tokens",
    ]
    for code in codes:
        db.add(
            BillingPlanEntitlement(
                plan_id=tier.id,
                resource_code=code,
                unit="unit",
                included_units=included,
                hard_limit_units=100,
                overage_rate_minor_per_unit=Decimal(str(rate)),
                overage_behavior="prepaid",
            )
        )
    model = PlatformModel(
        code="model",
        display_name="model",
        provider_type="openai",
        upstream_model_name="model",
        base_url="https://example.test",
        enabled=True,
    )
    db.add(model)
    db.flush()
    price = PlatformModelPrice(
        platform_model_id=model.id,
        revision=1,
        currency="CNY",
        input_per_million_minor=1_000_000,
        output_per_million_minor=2_000_000,
        effective_from=datetime.now(UTC) - timedelta(days=1),
    )
    db.add(price)
    db.flush()
    amount, currency, snapshot = quote_subscription(db, tenant.id, "purchase", tier.id)
    order = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant.id,
        plan_id=tier.id,
        pricing_snapshot=snapshot,
        subscription_id=None,
        currency=currency,
        amount_minor=amount,
    )
    apply_subscription_payment(db, order)
    db.flush()
    set_overage_policy(
        db, tenant.id, enabled=True, budget_minor=cap, resource_codes=codes, actor_user_id=actor.id
    )
    if wallet:
        post_transaction(
            db,
            tenant_id=tenant.id,
            currency="CNY",
            kind="payment",
            reference_id=str(uuid4()),
            idempotency_key=str(uuid4()),
            positive_account="wallet",
            negative_account="clearing",
            amount_minor=wallet,
        )
    db.commit()
    return tenant.id, actor.id, order, price.id


def reserve(db, tenant, key, *, source="byok", price=None, prompt=1, completion=1):
    return reserve_gateway_request(
        db,
        tenant_id=tenant,
        idempotency_key=key,
        request_hash=key,
        model_source=source,
        input_token_reservation=prompt,
        output_token_reservation=completion,
        price_version_id=price,
    ).reservation_id


def finish(db, tenant, actor, res, *, source="byok", usage=None, unknown=False):
    rec = UsageRecord(
        id=uuid4(),
        request_id=str(uuid4()),
        tenant_id=tenant,
        user_id=actor,
        persona_slug="test",
        provider_type="openai",
        model_name="test",
        status="succeeded",
        model_source=source,
        latency_ms=1,
    )
    finalize_gateway_request(
        db,
        reservation_id=res,
        usage_record=rec,
        trusted_usage=usage,
        usage_unknown=unknown,
        response_status=200,
        response_json={"ok": True},
    )


def test_gated_prepaid_wallet_cap_and_replay(db, monkeypatch):
    tenant, actor, _, _ = setup_tenant(db, wallet=2, cap=2)
    held = reserve(db, tenant, "once")
    assert held_wallet_minor(db, tenant, "CNY") == 2
    with pytest.raises(HTTPException) as exc:
        reserve(db, tenant, "parallel")
    assert exc.value.detail["code"] == "overage_cap_exceeded"
    finish(db, tenant, actor, held, usage={"prompt_tokens": 100, "completion_tokens": 50})
    assert reserve(db, tenant, "once") == held
    assert wallet_balance_minor(db, tenant, "CNY") == 0
    assert held_wallet_minor(db, tenant, "CNY") == 0
    set_overage_policy(
        db,
        tenant,
        enabled=True,
        budget_minor=10,
        resource_codes=["api_requests"],
        actor_user_id=actor,
    )
    db.commit()
    with pytest.raises(HTTPException) as exc:
        reserve(db, tenant, "insufficient")
    assert exc.value.detail["code"] == "wallet_balance_insufficient"
    monkeypatch.setenv("SUPERNOVA_BILLING_SANDBOX_OVERAGE_ENABLED", "false")
    get_settings.cache_clear()
    with pytest.raises(HTTPException) as exc:
        reserve(db, tenant, "paused")
    assert exc.value.detail["code"] == "quota_exceeded"


def test_unknown_tokens_use_verified_usage_and_keep_hold(db, monkeypatch):
    tenant, actor, _, price = setup_tenant(db)
    first = reserve(db, tenant, "unknown", source="platform", price=price, prompt=3, completion=2)
    finish(db, tenant, actor, first, source="platform", unknown=True)
    assert held_wallet_minor(db, tenant, "CNY") == 7
    assert wallet_balance_minor(db, tenant, "CNY") == 10
    settle_unknown_reservation_with_usage(
        db,
        reservation_id=first,
        actor_user_id=actor,
        prompt_tokens=2,
        completion_tokens=1,
        reason="Test merchant verified usage",
    )
    assert wallet_balance_minor(db, tenant, "CNY") == 6
    assert held_wallet_minor(db, tenant, "CNY") == 0
    second = reserve(db, tenant, "release", source="platform", price=price)
    finish(db, tenant, actor, second, source="platform", unknown=True)
    release_unknown_reservation(db, reservation_id=second, actor_user_id=actor, reason="no usage")
    assert held_wallet_minor(db, tenant, "CNY") == 0
    third = reserve(db, tenant, "before-cutover", source="platform", price=price)
    finish(db, tenant, actor, third, source="platform", unknown=True)
    monkeypatch.setenv(
        "SUPERNOVA_BILLING_SANDBOX_OVERAGE_EFFECTIVE_AT", datetime.now(UTC).isoformat()
    )
    get_settings.cache_clear()
    settle_unknown_reservation_with_usage(
        db,
        reservation_id=third,
        actor_user_id=actor,
        prompt_tokens=1,
        completion_tokens=1,
        reason="Verified after restart",
    )
    assert wallet_balance_minor(db, tenant, "CNY") == 6
    fresh = reserve(db, tenant, "after-cutover", source="platform", price=price)
    finish(
        db,
        tenant,
        actor,
        fresh,
        source="platform",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
    )
    assert wallet_balance_minor(db, tenant, "CNY") == 3


def test_small_charges_round_cumulatively(db):
    tenant, actor, _, _ = setup_tenant(db, rate="0.24")
    for i in range(10):
        finish(db, tenant, actor, reserve(db, tenant, str(i)))
    assert wallet_balance_minor(db, tenant, "CNY") == 8
    assert db.scalar(select(func.sum(BillingReservation.overage_amount_exact))) == Decimal("2.4")
    assert (
        db.scalar(
            select(func.count(BillingLedgerTransaction.id)).where(
                BillingLedgerTransaction.kind == "usage_overage"
            )
        )
        == 2
    )


def test_paid_terms_renew_change_cancel_and_block_after_refund(db, monkeypatch):
    tenant, actor, first, _ = setup_tenant(db, legacy=True)
    current = db.get(TenantSubscription, first.subscription_id)
    premium = plan(2000, "premium")
    db.add(premium)
    db.flush()
    last = current
    for kind, tier in [
        ("renew", first.plan_id),
        ("upgrade", premium.id),
        ("downgrade", first.plan_id),
    ]:
        amount, currency, snap = quote_subscription(db, tenant, kind, tier)
        order = SimpleNamespace(
            id=uuid4(),
            tenant_id=tenant,
            plan_id=tier,
            pricing_snapshot=snap,
            subscription_id=None,
            currency=currency,
            amount_minor=amount,
        )
        apply_subscription_payment(db, order)
        following = db.get(TenantSubscription, order.subscription_id)
        assert following.current_period_start.replace(
            tzinfo=UTC
        ) == last.current_period_end.replace(tzinfo=UTC)
        assert (
            get_current_subscription(db, tenant, following.current_period_start)[0].id
            == following.id
        )
        last = following
    assert cancel_subscription(db, tenant, actor_user_id=actor).id == last.id
    assert last.cancel_at_period_end and get_current_subscription(db, tenant)[0].id == current.id
    first.refunded_minor = first.amount_minor // 2
    apply_subscription_refund(db, first, None)
    assert current.status == "sandbox"
    first.refunded_minor = first.amount_minor
    apply_subscription_refund(db, first, None)
    db.commit()
    assert current.status == "refunded"
    assert get_current_subscription(db, tenant) is None
    with pytest.raises(HTTPException) as denied:
        reserve(db, tenant, "legacy-after-refund")
    assert denied.value.detail["code"] == "subscription_required"
    monkeypatch.setenv("SUPERNOVA_PAYMENT_SIMULATOR_ENABLED", "false")
    get_settings.cache_clear()
    assert get_current_subscription(db, tenant, last.current_period_start) is None
    with pytest.raises(HTTPException) as denied:
        reserve(db, tenant, "legacy-after-pause")
    assert denied.value.detail["code"] == "subscription_required"


def test_concurrent_prepaid_holds_postgres(pg_sessions):
    with pg_sessions() as db:
        tenant, _, _, _ = setup_tenant(db, wallet=2, cap=10)
    barrier = Barrier(2)

    def attempt(key):
        with pg_sessions() as db:
            barrier.wait(timeout=10)
            try:
                reserve(db, tenant, key)
                return "held"
            except HTTPException as exc:
                return exc.detail["code"]

    with ThreadPoolExecutor(2) as executor:
        assert sorted(executor.map(attempt, ["a", "b"])) == ["held", "wallet_balance_insufficient"]
    with pg_sessions() as db:
        assert held_wallet_minor(db, tenant, "CNY") == wallet_balance_minor(db, tenant, "CNY") == 2


def test_ai_point_split_shared_wallet_replay_and_byok(db):
    from app.billing.entitlements import build_entitlement_snapshot, check_persona_capacity

    tenant, actor, order, price = setup_tenant(db, wallet=1000, cap=1000)
    previous = db.scalars(select(BillingPlanEntitlement)).all()
    for item in previous:
        db.delete(item)
    db.add_all([
        BillingPlanEntitlement(plan_id=order.plan_id, resource_code="ai_points", unit="点",
                               included_units=800, overage_behavior="prepaid",
                               overage_rate_minor_per_unit=Decimal("0.0008")),
        BillingPlanEntitlement(plan_id=order.plan_id, resource_code="persona_slots", unit="个",
                               included_units=0, overage_rate_minor_per_unit=0),
    ])
    db.flush()
    set_overage_policy(db, tenant, enabled=True, budget_minor=1000, resource_codes=["ai_points"],
                       actor_user_id=actor)
    db.commit()
    with pytest.raises(HTTPException) as denied:
        check_persona_capacity(db, tenant)
    assert denied.value.detail["code"] == "persona_limit_reached"
    usage = {"prompt_tokens": 2000, "completion_tokens": 200}
    res = reserve(db, tenant, "mixed", source="platform", price=price, prompt=2000, completion=200)
    finish(db, tenant, actor, res, source="platform", usage=usage)
    assert reserve(db, tenant, "mixed", source="platform", price=price) == res
    assert db.get(BillingReservation, res).overage_amount_exact == Decimal("1.6")
    assert wallet_balance_minor(db, tenant, "CNY") == 998
    finish(db, tenant, actor, reserve(db, tenant, "own-key"), usage=usage)
    resources = {r.resource_code: r for r in build_entitlement_snapshot(db, tenant).resources}
    assert resources["ai_points"].used_units == 2800
    assert resources["ai_points"].remaining_units == 0
    assert wallet_balance_minor(db, tenant, "CNY") == 998


def test_annual_points_months_stay_anchored_across_leap_day():
    from app.billing.commercial import allowance_window

    start = datetime(2024, 1, 31, 12, tzinfo=UTC)
    term = SimpleNamespace(current_period_start=start, current_period_end=start.replace(year=2025))
    february = start.replace(month=2, day=29)
    march = start.replace(month=3)
    assert allowance_window(term, True, february - timedelta(seconds=1)) == (start, february)
    assert allowance_window(term, True, february) == (february, march)
    assert allowance_window(term, True, march) == (march, start.replace(month=4, day=30))


def test_live_overage_requires_fresh_consent_and_only_spends_live_funds(db, monkeypatch):
    tenant, actor, order, price = setup_tenant(db, wallet=10000, cap=1000)
    term = db.get(TenantSubscription, order.subscription_id)
    term.status = "wechat_paid"
    for item in db.scalars(select(BillingPlanEntitlement)):
        db.delete(item)
    db.add(BillingPlanEntitlement(
        plan_id=order.plan_id, resource_code="ai_points", unit="点",
        included_units=800, overage_behavior="prepaid",
        overage_rate_minor_per_unit=Decimal("0.0008"),
    ))
    db.commit()
    monkeypatch.setenv("SUPERNOVA_WECHAT_NATIVE_ENABLED", "true")
    get_settings.cache_clear()

    def call():
        return reserve(db, tenant, "paid", source="platform", price=price,
                       prompt=2000, completion=200)

    with pytest.raises(HTTPException) as denied:
        call()
    assert denied.value.detail["code"] == "quota_exceeded"
    set_overage_policy(db, tenant, enabled=True, budget_minor=1000, resource_codes=["ai_points"],
                       actor_user_id=actor)
    db.commit()
    with pytest.raises(HTTPException) as empty:
        call()
    assert empty.value.detail["code"] == "wallet_balance_insufficient"
    post_transaction(db, tenant_id=tenant, currency="CNY", mode="live", kind="payment",
                     reference_id="native-test", idempotency_key="native-test",
                     positive_account="wallet", negative_account="clearing", amount_minor=1000)
    db.commit()
    res = call()
    finish(db, tenant, actor, res, source="platform",
           usage={"prompt_tokens": 2000, "completion_tokens": 200})
    assert wallet_balance_minor(db, tenant, "CNY", "live") == 998
    assert wallet_balance_minor(db, tenant, "CNY", "sandbox") == 10000
