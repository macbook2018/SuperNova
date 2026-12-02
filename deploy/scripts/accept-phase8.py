"""Capture operator-side channel evidence for a manual WeChat test (Python 3.6+)."""

import argparse
import hashlib
import ipaddress
import json
import os
import sys
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID


MAX_RESPONSE = 8 * 1024 * 1024


class ProbeError(Exception):
    """Only operator-safe messages may be printed."""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def origin_url(value):
    require(not any(c.isspace() or c in "\\?#" or ord(c) < 32 for c in value),
            "Invalid origin; supply the API origin without /v1")
    origin = urlsplit(value)
    require(origin.hostname and origin.username is None and origin.password is None
            and origin.path in ("", "/") and (origin.port is None or origin.port > 0),
            "Invalid origin; supply the API origin without /v1")
    if origin.scheme != "https":
        try:
            local = ipaddress.ip_address(origin.hostname).is_loopback
        except ValueError:
            local = origin.hostname == "localhost"
        require(origin.scheme == "http" and local, "HTTP is supported only on loopback")
    return value.rstrip("/")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reader(origin):
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def get(path, token):
        request = Request(origin + path, headers={
            "Authorization": "Bearer " + token, "Accept": "application/json",
        }, method="GET")
        try:
            with opener.open(request, timeout=20) as response:
                require(response.status == 200, "Unexpected HTTP status")
                body = response.read(MAX_RESPONSE + 1)
                require(len(body) <= MAX_RESPONSE, "API response exceeded size limit")
                return json.loads(body.decode("utf-8")), response.headers
        except HTTPError as exc:
            exc.close()
            # Response bodies and redirect destinations can contain private data.
            raise ProbeError("GET {} returned HTTP {}".format(path.split("?")[0].split("/")[1],
                                                              exc.code)) from None
        except (OSError, URLError, HTTPException):
            raise ProbeError("Cannot reach API; check origin, TLS and connectivity") from None

    return get


def fingerprint(*fields):
    raw = json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()[:24]


def counts_from(obj, fields):
    counters = {field: obj[field] for field in fields}
    require(all(type(value) is int and value >= 0 for value in counters.values()),
            "Invalid channel counters")
    return counters


CHANNEL_COUNTS = ("received", "sent", "failed")
USAGE_COUNTS = ("requests", "chat", "audio_transcription", "failed")


def usage_totals(summary, channel_id):
    require(summary.get("channel_account_id") == channel_id,
            "API did not confirm a usage summary for this channel")
    values = summary["all_time"]
    totals = counts_from({
        "requests": values["requests"],
        "chat": values["chat_requests"],
        "audio_transcription": values["audio_transcriptions"],
        "failed": values["failed_requests"],
    }, USAGE_COUNTS)
    require(totals["chat"] + totals["audio_transcription"] == totals["requests"]
            and totals["failed"] <= totals["requests"], "Inconsistent API usage totals")
    return totals


def compare(before, current):
    require(before["version"] == current["version"] and before["scope"] == current["scope"],
            "Baseline belongs to another version, origin, user, channel or binding")
    old_usage = counts_from(before["usage"], USAGE_COUNTS)
    delta = {k: current["usage"][k] - old_usage[k] for k in USAGE_COUNTS}
    require(min(delta.values()) >= 0, "Cumulative usage decreased; take a new baseline")
    current["usage_since_before"] = delta
    # Official delivery failures can revise a previously accepted send downward.
    previous = counts_from(before["counts"], CHANNEL_COUNTS)
    current["delta"] = {k: current["counts"][k] - previous[k] for k in CHANNEL_COUNTS}


def capture(origin, channel_id, jwt, key=None, expected_persona=None, before=None):
    get = reader(origin)
    me, _ = get("/auth/me", jwt)
    channel, _ = get("/channel-accounts/" + channel_id, jwt)
    require(channel["id"] == channel_id, "Unexpected channel returned by API")
    mode, status = channel["mode"], channel["status"]
    require(mode in ("wextool", "official", "astrbot")
            and status in ("waiting", "connected", "error", "stopped", "unavailable"),
            "Unexpected channel state")
    slug = channel["persona_slug"]
    require(bool(slug) and (expected_persona is None or slug == expected_persona),
            "Channel persona does not match expected persona")
    models_check = "not_requested"
    if key is not None:
        require(mode == "wextool", "Only WeXTool direct channels accept a client API key")
        models, headers = get("/v1/models", key)
        require(headers.get("X-SuperNova-Channel-Account-ID") == channel_id,
                "API key does not identify this channel")
        require([model["id"] for model in models["data"]] == [slug],
                "API key does not list exactly the bound persona")
        models_check = "bound_channel_and_persona_match"

    summary, _ = get("/usage/summary?channel_account_id=" + channel_id, jwt)
    usage = usage_totals(summary, channel_id)
    usage["scope"] = "current_tenant_user"
    counters = counts_from({k: channel[k + "_count"] for k in CHANNEL_COUNTS}, CHANNEL_COUNTS)
    snap = {
        "version": 2,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "scope": fingerprint(origin, me["tenant"]["id"], me["user"]["id"], channel_id,
                             channel["source_account_id"], channel["api_key_id"],
                             channel["persona_id"], slug, mode),
        "persona": fingerprint(channel["persona_id"]),
        "expected_persona_match": True if expected_persona is not None else None,
        "mode": mode, "status": status, "enabled": channel["enabled"],
        "models_check": models_check, "usage": usage,
        "counts": counters,
        "terminal_delivery": "unverified",
    }
    if before is not None:
        compare(before, snap)
    return snap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default="http://127.0.0.1:18082",
                        help="API origin; use HTTPS outside loopback")
    parser.add_argument("--channel-id", required=True, help="Channel account UUID")
    parser.add_argument("--expect-persona", metavar="SLUG", help="Check intended Persona slug")
    parser.add_argument("--before", metavar="FILE", help="Compare a prior JSON snapshot")
    args = parser.parse_args()
    try:
        origin = origin_url(args.origin)
        jwt = os.environ.get("SUPERNOVA_QA_ACCESS_TOKEN")
        require(jwt, "Set SUPERNOVA_QA_ACCESS_TOKEN to a test tenant access token")
        before = None
        if args.before:
            with open(args.before, encoding="utf-8") as handle:
                before = json.loads(handle.read(32769))
            require(isinstance(before, dict), "Invalid snapshot")
        report = capture(origin, str(UUID(args.channel_id)), jwt,
                         os.environ.get("SUPERNOVA_QA_CHANNEL_KEY") or None,
                         args.expect_persona, before)
    except ProbeError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError, KeyError, AttributeError, IndexError, RecursionError):
        print('{"error":"Invalid origin, API response or baseline snapshot"}', file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
