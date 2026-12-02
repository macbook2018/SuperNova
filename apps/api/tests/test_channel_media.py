import io
import wave
from uuid import UUID

import pytest
from app.api import gateway
from app.audio.configuration import missing_audio_configuration
from app.core.config import Settings
from app.main import app
from app.models.billing import BillingUsageEvent
from app.models.usage import UsageRecord
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_gateway import (
    FakeClient,
    FakeResponse,
    _sample_silk_audio,
    create_persona,
    create_provider,
    jwt_headers,
    register,
)
from test_gateway import client as gateway_client

client = gateway_client


def test_partial_audio_configuration_allows_other_channels_to_start() -> None:
    settings = Settings(
        _env_file=None,
        audio_transcription_model="model",
        audio_transcription_base_url=None,
        audio_transcription_credential_ref=" ",
    )
    assert missing_audio_configuration(settings) == [
        "SUPERNOVA_AUDIO_TRANSCRIPTION_BASE_URL",
        "SUPERNOVA_AUDIO_TRANSCRIPTION_CREDENTIAL_REF",
    ]


@pytest.mark.parametrize("credentials", ["{}", "bad json", "[]", '{"asr": ""}'])
def test_audio_diagnostics_identify_unusable_credential_store(credentials: str) -> None:
    settings = Settings(
        _env_file=None,
        audio_transcription_base_url="https://speech.example/v1",
        audio_transcription_model="model",
        audio_transcription_credential_ref="asr",
        platform_credentials_json=credentials,
    )
    assert missing_audio_configuration(settings) == ["SUPERNOVA_PLATFORM_CREDENTIALS_JSON"]


def test_bound_wextool_media_round_trip(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    tokens = register(client)
    admin_headers = jwt_headers(tokens)
    provider = create_provider(client, tokens)
    persona = create_persona(client, tokens, provider["id"])
    create_persona(client, tokens, provider["id"], "second-persona")
    created_key = client.post("/api-keys", headers=admin_headers, json={"name": "微信一号"}).json()
    bound = client.post(
        "/channel-accounts",
        headers=admin_headers,
        json={
            "name": "一号",
            "platform": "wechat",
            "mode": "wextool",
            "account_wxid": "wxid_login",
            "persona_id": persona["id"],
            "api_key_id": created_key["api_key"]["id"],
        },
    )
    assert bound.status_code == 201, bound.text
    account = bound.json()
    account_url = "/channel-accounts/" + account["id"]
    headers = {"Authorization": "Bearer " + created_key["secret"]}
    assert client.post(account_url + "/start", headers=admin_headers).status_code == 200
    models = client.get("/v1/models", headers=headers)
    assert models.status_code == 200
    assert [entry["id"] for entry in models.json()["data"]] == [persona["slug"]]

    # The WeXTool multipart request carries only the SILK file and the account's key.
    voice = {"files": {"file": ("voice.silk", _sample_silk_audio(), "audio/silk")}}
    empty_settings = Settings(_env_file=None, audio_transcription_base_url=None)
    monkeypatch.setattr(gateway, "get_settings", lambda: empty_settings)
    monkeypatch.setattr("app.api.channel_accounts.get_settings", lambda: empty_settings)
    no_config = client.post("/v1/audio/transcriptions", headers=headers, **voice)
    assert no_config.status_code == 503
    assert "SUPERNOVA_AUDIO_TRANSCRIPTION_BASE_URL" in no_config.json()["error"]["message"]
    diagnostics = client.get("/channel-accounts", headers=admin_headers).json()[0]
    assert diagnostics["last_error_code"] == "audio_transcription_not_configured"
    assert "SUPERNOVA_AUDIO_TRANSCRIPTION_BASE_URL" in diagnostics["audio_missing"]
    settings = Settings(
        _env_file=None,
        audio_transcription_base_url="https://speech.example/v1",
        audio_transcription_model="test-asr",
        audio_transcription_credential_ref="asr",
        platform_credentials_json='{"asr":"test-platform-key"}',
    )
    monkeypatch.setattr(gateway, "get_settings", lambda: settings)
    monkeypatch.setattr("app.billing.credentials.get_settings", lambda: settings)
    transcript = "今天下午三点开会"
    chat_inputs = []
    asr_calls = []

    class Upstream(FakeClient):
        def post(self, url, headers, **kwargs):
            if url.endswith("/audio/transcriptions"):
                filename, audio, media_type = kwargs["files"]["file"]
                assert filename == "message.wav" and media_type == "audio/wav"
                with wave.open(io.BytesIO(audio)) as decoded:
                    assert (decoded.getnchannels(), decoded.getsampwidth()) == (1, 2)
                    assert decoded.getframerate() == 24000 and decoded.getnframes() > 0
                assert headers["Authorization"] == "Bearer test-platform-key"
                assert kwargs["data"] == {"model": "test-asr"}
                asr_calls.append(True)
                return FakeResponse({"text": transcript})
            assert url.endswith("/chat/completions")
            messages = kwargs["json"]["messages"]
            assert messages[0]["content"].startswith(persona["system_prompt"])
            chat_inputs.append(messages[-1]["content"])
            return FakeResponse(
                {
                    "choices": [{"message": {"role": "assistant", "content": "收到"}}],
                    "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8},
                }
            )

    monkeypatch.setattr(gateway.httpx, "Client", Upstream)
    voice_headers = {**headers, "Idempotency-Key": "wx-voice-event-1"}
    transcription = client.post("/v1/audio/transcriptions", headers=voice_headers, **voice)
    assert transcription.status_code == 200, transcription.text
    assert transcription.json() == {"text": transcript}
    rotated_key = client.post(f"/api-keys/{account['api_key_id']}/rotate", headers=admin_headers)
    assert rotated_key.status_code == 200, rotated_key.text
    revoked = client.post("/v1/audio/transcriptions", headers=voice_headers, **voice)
    assert revoked.status_code == 401
    headers = {"Authorization": "Bearer " + rotated_key.json()["secret"]}
    voice_headers = {**headers, "Idempotency-Key": "wx-voice-event-1"}
    replay = client.post("/v1/audio/transcriptions", headers=voice_headers, **voice)
    assert replay.status_code == 200, replay.text
    assert replay.json() == transcription.json()
    assert len(asr_calls) == 1
    # A valid 1x1 PNG is used for both the native emoji preview and ordinary image.
    image = {
        "type": "image_url",
        "image_url": {
            "url": (
                "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8A"
                "AAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
            )
        },
    }
    expected = [
        transcription.json()["text"],
        "你好",
        [{"type": "text", "text": "[旺柴]"}, image],
        [image],
    ]
    # Only the simulated replay-capable voice flow supplies a stable event key.
    # The remaining calls use the headers sent by the current WeXTool client.
    for request_headers, content in zip(
        [voice_headers, headers, headers, headers], expected, strict=True
    ):
        response = client.post(
            "/v1/chat/completions",
            headers=request_headers,
            json={
                "model": persona["slug"],
                "account_wxid": "wxid_login",
                "user": "wxid_friend",
                "sender_profile": {"wxid": "wxid_friend"},
                "messages": [{"role": "user", "content": content}],
                "stream": False,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "收到"
    assert chat_inputs == expected

    usage_response = client.get("/usage/records", headers=admin_headers)
    assert usage_response.status_code == 200
    usage_rows = usage_response.json()
    assert len(usage_rows) == 5
    assert all(row["channel_account_id"] == account["id"] for row in usage_rows)
    chat_sessions = {
        row["channel_session_id"] for row in usage_rows if row["request_type"] == "chat"
    }
    assert len(chat_sessions) == 1 and None not in chat_sessions
    audio_usage = [row for row in usage_rows if row["request_type"] == "audio_transcription"]
    assert len(audio_usage) == 1 and audio_usage[0]["channel_session_id"] is None
    totals = client.get(
        "/usage/summary", headers=admin_headers, params={"channel_account_id": account["id"]}
    ).json()["all_time"]
    assert totals["requests"] == 5
    assert totals["chat_requests"] == 4 and totals["audio_transcriptions"] == 1

    with app.state.test_session_factory() as db:
        records = list(db.scalars(select(UsageRecord)))
        assert sorted(row.request_type for row in records) == ["audio_transcription"] + ["chat"] * 4
        assert all(row.channel_account_id == UUID(account["id"]) for row in records)
        audio_row = next(row for row in records if row.request_type == "audio_transcription")
        assert audio_row.total_tokens is None
        assert sorted(
            db.scalars(
                select(BillingUsageEvent.resource_code).where(
                    BillingUsageEvent.source_usage_record_id == audio_row.id
                )
            )
        ) == ["api_requests", "platform_model_requests"]

    client.post(account_url + "/stop", headers=admin_headers).raise_for_status()
    denied = client.post("/v1/audio/transcriptions", headers=voice_headers, **voice)
    assert denied.status_code in {403, 409}
    assert len(asr_calls) == 1
