from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from uuid import UUID, uuid4

from app.api import gateway
from app.db.session import get_db
from app.main import app, asgi_app
from app.models.billing import (
    BillingLedgerPosting,
    BillingLedgerTransaction,
    BillingPlan,
    BillingPlanEntitlement,
    BillingReservation,
    BillingReservationItem,
    BillingUsageEvent,
    PlatformModel,
    PlatformModelPrice,
)
from app.models.channel import ChannelAccount
from app.models.usage import ChannelChatReceipt, UsageRecord
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_gateway import FakeClient, FakeResponse, jwt_headers, register
from test_metering_postgres import postgres_session_factory

pg_sessions = postgres_session_factory


def _seed_plan_and_model(sessions):
    plan_id, model_id = uuid4(), uuid4()
    with sessions() as db:
        db.add(
            BillingPlan(
                id=plan_id,
                code="channel-test",
                revision=1,
                name="渠道验收",
                billing_interval="month",
                currency="CNY",
                subscription_price_minor=0,
                status="active",
            )
        )
        db.add(
            PlatformModel(
                id=model_id,
                code="channel-model",
                display_name="渠道模型",
                provider_type="deepseek",
                upstream_model_name="chat",
                base_url="https://example.com",
                credential_ref="test",
                enabled=True,
            )
        )
        db.flush()
        for resource, unit, limit in (
            ("api_requests", "requests", 2),
            ("platform_model_requests", "requests", 2),
            ("platform_input_tokens", "tokens", 4096),
            ("platform_output_tokens", "tokens", 4096),
        ):
            db.add(
                BillingPlanEntitlement(
                    plan_id=plan_id,
                    resource_code=resource,
                    unit=unit,
                    included_units=limit,
                    hard_limit_units=limit,
                    overage_rate_minor_per_unit=0,
                    overage_behavior="block",
                )
            )
        db.add(
            PlatformModelPrice(
                platform_model_id=model_id,
                revision=1,
                currency="CNY",
                input_per_million_minor=1000000,
                output_per_million_minor=1000000,
                effective_from=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        db.commit()
    return plan_id, model_id


def _bind(client, owner, persona, wxid):
    key = client.post("/api-keys", headers=owner, json={"name": wxid}).json()
    response = client.post(
        "/channel-accounts",
        headers=owner,
        json={
            "name": wxid,
            "mode": "wextool",
            "platform": "wechat",
            "account_wxid": wxid,
            "persona_id": persona["id"],
            "api_key_id": key["api_key"]["id"],
        },
    )
    assert response.status_code == 201, response.text
    account_id = response.json()["id"]
    client.post(f"/channel-accounts/{account_id}/start", headers=owner).raise_for_status()
    return UUID(account_id), {
        "headers": {
            "Authorization": "Bearer " + key["secret"],
            "Idempotency-Key": "same-stable-event",
            "X-SuperNova-No-Reply": "1",
        },
        "json": {
            "model": persona["slug"],
            "account_wxid": wxid,
            "user": "wxid_shared_contact",
            "sender_profile": {"wxid": "wxid_shared_contact"},
            "messages": [{"role": "user", "content": "你好"}],
        },
    }


def test_concurrent_channel_retry_and_separate_login_shadow_metering(pg_sessions, monkeypatch):
    def sessions():
        with pg_sessions() as db:
            yield db

    plan_id, model_id = _seed_plan_and_model(pg_sessions)
    monkeypatch.setitem(app.dependency_overrides, get_db, sessions)
    monkeypatch.setattr(app.state, "test_session_factory", pg_sessions, raising=False)
    monkeypatch.setattr(app.state, "test_billing_plan_id", plan_id, raising=False)
    monkeypatch.setattr(gateway, "_validate_provider_target", lambda _url: None)
    monkeypatch.setattr(gateway, "resolve_platform_api_key", lambda _ref: "test-key")
    in_provider, release_provider = Event(), Event()
    call_ids = []

    class SlowUpstream(FakeClient):
        def post(self, url, headers, json):
            call_ids.append(headers["X-Request-ID"])
            in_provider.set()
            assert release_provider.wait(timeout=10)
            return FakeResponse(
                {
                    "choices": [{"message": {"role": "assistant", "content": "已收到"}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }
            )

    with TestClient(asgi_app) as client:
        owner = jwt_headers(register(client))
        chosen = client.post(
            "/personas",
            headers=owner,
            json={
                "name": "客服",
                "slug": "support",
                "system_prompt": "你是客服。",
                "model_source": "platform",
                "platform_model_id": str(model_id),
            },
        )
        assert chosen.status_code == 201, chosen.text
        a, payload_a = _bind(client, owner, chosen.json(), "wxid_a")
        b, payload_b = _bind(client, owner, chosen.json(), "wxid_b")
        monkeypatch.setattr(gateway.httpx, "Client", SlowUpstream)
        route = "/v1/chat/completions"
        start = Barrier(2)

        def post_first_delivery():
            start.wait(timeout=10)
            return client.post(route, **payload_a)

        with ThreadPoolExecutor(max_workers=2) as executor:
            deliveries = [executor.submit(post_first_delivery) for _ in range(2)]
            try:
                assert in_provider.wait(timeout=10)
                finished, running = wait(deliveries, return_when=FIRST_COMPLETED, timeout=10)
                assert len(finished) == len(running) == 1
                duplicate = finished.pop().result()
                assert duplicate.status_code == 409, duplicate.text
                assert duplicate.json()["error"]["code"] == "idempotency_in_progress"
            finally:
                release_provider.set()
            assert running.pop().result(timeout=10).status_code == 200
        replay = client.post(route, **payload_a)
        assert replay.status_code == 204 and not replay.content
        assert replay.headers["X-SuperNova-Channel-Result"] == "duplicate"
        assert client.post(route, **payload_b).status_code == 200
        assert len(set(call_ids)) == len(call_ids) == 2

    with pg_sessions() as db:
        accounts = list(db.scalars(select(ChannelAccount)))
        assert {row.id for row in accounts} == {a, b}
        assert [(row.received_count, row.sent_count, row.failed_count) for row in accounts] == [
            (1, 1, 0),
            (1, 1, 0),
        ]
        receipts = list(db.scalars(select(ChannelChatReceipt)))
        assert len({r.session_id for r in receipts}) == 2
        assert sorted(r.state for r in receipts) == ["succeeded", "succeeded"]
        usage = list(db.scalars(select(UsageRecord)))
        assert len(usage) == 2 and {u.channel_account_id for u in usage} == {a, b}
        assert list(db.scalars(select(BillingReservation.state))) == ["settled", "settled"]
        resources = {
            "api_requests": 1,
            "platform_model_requests": 1,
            "platform_input_tokens": 12,
            "platform_output_tokens": 8,
        }
        reservations = list(db.scalars(select(BillingReservationItem)))
        assert len(reservations) == 8
        assert all(
            r.state == "settled" and r.consumed_units == resources[r.resource_code]
            for r in reservations
        )
        for record in usage:
            events = list(
                db.scalars(
                    select(BillingUsageEvent).where(
                        BillingUsageEvent.source_usage_record_id == record.id
                    )
                )
            )
            assert len(events) == len(resources)
            assert {e.resource_code: e.quantity_units for e in events} == resources
        transactions = list(db.scalars(select(BillingLedgerTransaction)))
        assert len(transactions) == 4 and all(tx.mode == "shadow" for tx in transactions)
        for tx in transactions:
            amounts = sorted(
                db.scalars(
                    select(BillingLedgerPosting.amount_minor).where(
                        BillingLedgerPosting.transaction_id == tx.id
                    )
                )
            )
            assert amounts in ([-12, 12], [-8, 8])
