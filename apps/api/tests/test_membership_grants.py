from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

from alembic import command
from app.api.membership_grants import MembershipGrant, grant_membership
from app.billing.commercial import quote_subscription, subscription_period_end
from app.models.billing import BillingLedgerTransaction, BillingPlanEntitlement, TenantSubscription
from app.models.identity import Tenant, TenantMembership, User
from app.models.payments import PaymentOrder
from app.models.platform_rbac import PlatformAdminAuditLog
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_commercial_overage import plan
from test_knowledge_index_migration import migrated_schema
from test_phase5d_flow import ok
from test_platform_rbac import _assign_role, _headers, _register, _seed_role, rbac_environment

workspace = rbac_environment
pg_schema = migrated_schema


def test_concurrent_grant_after_paid_term_is_applied_once(pg_schema):
    engine, config = pg_schema
    command.upgrade(config, "head")
    now = datetime.now(UTC)
    with Session(engine) as db:
        user = User(email="manual@example.com", display_name="member", password_hash="test")
        staff = User(email="manual-admin@example.com", display_name="staff", password_hash="test")
        tenant, tier = Tenant(name="paid"), plan(29900, "annual")
        tier.billing_interval = "year"
        db.add_all([user, staff, tier, tenant])
        db.flush()
        db.add(TenantMembership(user_id=user.id, tenant_id=tenant.id))
        db.add(
            TenantSubscription(
                tenant_id=tenant.id,
                plan_id=tier.id,
                status="alipay_paid",
                current_period_start=now - timedelta(days=3),
                current_period_end=now + timedelta(days=7),
            )
        )
        actor = SimpleNamespace(
            user=SimpleNamespace(id=staff.id),
            platform_permissions={"platform.users.read", "platform.billing.manage"},
        )
        target = user.id
        payload = MembershipGrant(tenant_id=tenant.id, plan_id=tier.id)
        db.commit()
    barrier, key = Barrier(2), uuid4()

    def grant(_index):
        with Session(engine, expire_on_commit=False) as db:
            barrier.wait(timeout=10)
            return grant_membership(target, payload, actor, db, key, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(grant, range(2))
    assert a.id == b.id
    assert a.current_period_start == now + timedelta(days=7)
    assert a.current_period_end == subscription_period_end(a.current_period_start, "year")
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TenantSubscription)) == 2


def test_grant_membership_applies_plan_quotas_and_extends_once(workspace):
    client, sessions = workspace
    staff = _register(client, "membership-admin@example.com")
    buyer = _register(client, "member@example.com")
    other = _register(client, "different-member@example.com")
    tenant = UUID(buyer["tenant"]["id"])
    user = UUID(buyer["user"]["id"])
    path = f"/admin/billing/users/{user}/membership"
    with sessions() as db:
        role = _seed_role(
            db,
            code="grants",
            name="Grants",
            permissions=(
                "platform.billing.manage",
                "platform.billing.read",
                "platform.users.read",
            ),
        )
        _assign_role(db, user_id=UUID(staff["user"]["id"]), role=role)
        tier = plan(8900)
        team = Tenant(name="Team")
        db.add_all([tier, team])
        db.flush()
        db.add(TenantMembership(user_id=user, tenant_id=team.id, role="member"))
        db.add(
            BillingPlanEntitlement(
                plan_id=tier.id,
                resource_code="persona_slots",
                unit="个",
                included_units=2,
                hard_limit_units=2,
                overage_rate_minor_per_unit=0,
            )
        )
        db.commit()
        plan_id, team_id = tier.id, team.id
    options = ok(client.get(path, headers=_headers(staff)))
    assert {row["id"] for row in options} == {str(tenant), str(team_id)}
    assert all(row["term_ends_at"] is None for row in options)
    hdr = {**_headers(staff), "Idempotency-Key": str(uuid4())}
    payload = {"tenant_id": str(tenant), "plan_id": str(plan_id), "reason": "客服开通"}
    assert client.get(path, headers=_headers(buyer)).status_code == 403
    assert client.post(path, headers={**hdr, **_headers(buyer)}, json=payload).status_code == 403
    assert (
        client.post(
            path, headers=hdr, json={**payload, "tenant_id": other["tenant"]["id"]}
        ).status_code
        == 404
    )
    first = ok(client.post(path, headers=hdr, json=payload))
    assert first["status"] == "granted"
    first_start = datetime.fromisoformat(first["current_period_start"])
    first_end = datetime.fromisoformat(first["current_period_end"])
    assert first_end == subscription_period_end(first_start, "month")
    assert ok(client.post(path, headers=hdr, json=payload))["id"] == first["id"]
    assert client.post(path, headers=hdr, json={**payload, "reason": "改动"}).status_code == 409
    member_view = ok(client.get("/billing/entitlements", headers=_headers(buyer)))
    assert member_view["subscription"]["id"] == first["id"]
    assert member_view["resources"][0]["hard_limit_units"] == 2

    other_key = {**hdr, "Idempotency-Key": str(uuid4())}
    assert (
        client.post(
            path, headers=other_key, json={**payload, "expires_at": first_end.isoformat()}
        ).status_code
        == 422
    )
    custom_end = (first_end + timedelta(days=10)).isoformat()
    second = ok(client.post(path, headers=other_key, json={**payload, "expires_at": custom_end}))
    assert datetime.fromisoformat(second["current_period_start"]) == first_end
    assert datetime.fromisoformat(second["current_period_end"]) == datetime.fromisoformat(
        custom_end
    )
    directory = ok(
        client.get("/admin/platform/users?q=member@example.com", headers=_headers(staff))
    )
    target = next(row for row in directory["items"] if row["id"] == str(user))
    assert target["membership"]["state"] == "active"
    assert datetime.fromisoformat(target["membership"]["expires_at"]) == datetime.fromisoformat(
        custom_end
    )
    with sessions() as db:
        assert not db.scalar(select(func.count()).select_from(PaymentOrder))
        assert not db.scalar(select(func.count()).select_from(BillingLedgerTransaction))
        assert db.scalar(select(func.count()).select_from(TenantSubscription)) == 2
        assert (
            quote_subscription(db, tenant, "renew", plan_id)[2]["previous_term_id"] == second["id"]
        )
        audits = db.scalars(
            select(PlatformAdminAuditLog).where(
                PlatformAdminAuditLog.action == "platform.billing.membership.grant",
            )
        ).all()
        assert len(audits) == 2 and all(
            a.target_user_id == user and a.reason == "客服开通" for a in audits
        )
        db.get(User, user).status = "disabled"
        db.commit()
    assert ok(client.get(path, headers=_headers(staff))) == []
    assert client.post(path, headers=hdr, json=payload).status_code == 404


def test_private_trial_grant_catalog_and_purchase(workspace):
    from fastapi import HTTPException

    client, sessions = workspace
    staff = _register(client, "trial-admin@example.com")
    buyer = _register(client, "trial-member@example.com")
    tenant = UUID(buyer["tenant"]["id"])
    with sessions() as db:
        role = _seed_role(db, code="trials", name="Trials",
                          permissions=("platform.users.read", "platform.billing.manage"))
        _assign_role(db, user_id=UUID(staff["user"]["id"]), role=role)
        trial, paid = plan(0, "admin-trial-day"), plan(8900, "paid")
        trial.admin_only, trial.billing_interval = True, "day"
        db.add_all([trial, paid])
        db.commit()
        trial_id, paid_id = trial.id, paid.id
    assert all(p["id"] != str(trial_id) for p in ok(client.get(
        "/billing/plans", headers=_headers(buyer))))
    assert client.get("/admin/billing/plans", headers=_headers(buyer)).status_code == 403
    assert str(trial_id) in {p["id"] for p in ok(client.get(
        "/admin/billing/plans", headers=_headers(staff)))}
    payload = {"tenant_id": str(tenant), "plan_id": str(trial_id)}
    path = f"/admin/billing/users/{buyer['user']['id']}/membership"
    headers = {**_headers(staff), "Idempotency-Key": str(uuid4())}
    response = ok(client.post(path, headers=headers, json=payload))
    assert response["status"] == "trialing"
    assert (datetime.fromisoformat(response["current_period_end"])
            - datetime.fromisoformat(response["current_period_start"])) == timedelta(days=1)
    assert ok(client.post(path, headers=headers, json=payload))["id"] == response["id"]
    assert client.post(path, headers={**headers, "Idempotency-Key": str(uuid4())},
                       json=payload).status_code == 409
    with sessions() as db:
        for kind in ("purchase", "renew", "upgrade", "downgrade"):
            try:
                quote_subscription(db, tenant, kind, trial_id)
            except HTTPException as exc:
                assert exc.detail["code"] == "plan_unavailable"
            else:
                raise AssertionError("trial must never be purchasable")
        assert quote_subscription(db, tenant, "purchase", paid_id)[0] == 8900
