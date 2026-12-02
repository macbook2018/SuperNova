import importlib.util
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

path = Path(__file__).resolve().parents[3] / "deploy/scripts/accept-phase8.py"
spec = importlib.util.spec_from_file_location("accept_phase8", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_probe_does_not_forward_bearer_on_redirect():
    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/unexpected")
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Redirect) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            get = probe.reader("http://127.0.0.1:" + str(server.server_port))
            with pytest.raises(probe.ProbeError, match="HTTP 302"):
                get("/auth/me", "synthetic-token")
            assert paths == ["/auth/me"]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "origin",
    ["http://api.example.org", "https://user:pass@example.org", "https://example.org/v1"],
)
def test_invalid_origins_are_rejected_before_any_request(origin):
    with pytest.raises(probe.ProbeError):
        probe.origin_url(origin)


def snapshot(chats, scope="synthetic-binding"):
    return {
        "version": 2,
        "scope": scope,
        "counts": {"received": chats, "sent": chats, "failed": 0},
        "usage": {"requests": chats + 20, "chat": chats, "audio_transcription": 20, "failed": 2},
    }


def test_comparison_handles_large_history_and_async_delivery_failure():
    old = snapshot(980)
    now = snapshot(981)
    now["counts"]["sent"] = 979
    now["counts"]["failed"] = 1
    probe.compare(old, now)
    assert now["delta"] == {"received": 1, "sent": -1, "failed": 1}
    assert now["usage_since_before"] == {
        "requests": 1,
        "chat": 1,
        "audio_transcription": 0,
        "failed": 0,
    }


def test_comparison_rejects_changed_binding_and_decreasing_usage():
    with pytest.raises(probe.ProbeError, match="another version, origin, user, channel or binding"):
        probe.compare(snapshot(980, scope="other"), snapshot(981))
    with pytest.raises(probe.ProbeError, match="take a new baseline"):
        probe.compare(snapshot(980), snapshot(4))


@pytest.mark.parametrize("summary", [{"channel_account_id": "other"}, {"all_time": {}}])
def test_usage_totals_require_server_confirmation_of_channel(summary):
    with pytest.raises(probe.ProbeError, match="did not confirm"):
        probe.usage_totals(summary, "expected")


def test_probe_requires_exact_bound_channel_even_for_same_persona(monkeypatch):
    channel = {"id": "target", "mode": "wextool", "status": "connected", "persona_slug": "demo"}
    replies = [
        ({"tenant": {"id": "tenant"}, "user": {"id": "user"}}, {}),
        (channel, {}),
        ({"data": [{"id": "demo"}]}, {"X-SuperNova-Channel-Account-ID": "other-channel"}),
    ]
    monkeypatch.setattr(probe, "reader", lambda origin: lambda path, token: replies.pop(0))
    with pytest.raises(probe.ProbeError, match="does not identify this channel"):
        probe.capture("http://localhost", "target", "jwt", key="wrong-channel-secret")
