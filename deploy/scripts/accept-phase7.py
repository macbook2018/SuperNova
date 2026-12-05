"""Run on the Aliyun staging host. See docs/runbooks/phase7-acceptance.md."""

import base64
import fcntl
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID, uuid4

ORIGIN = "http://127.0.0.1:18082"
HTTP = build_opener(ProxyHandler({}))
PROJECT = ["docker", "compose", "--project-name", "supernova-staging", "--env-file", ".env",
           "--env-file", ".current-images.env", "-f", "compose.staging.yaml"]


def check(value, name):
    if not value:
        raise RuntimeError(name)


def report(test, **facts):
    print(json.dumps({"test": test, **facts}, ensure_ascii=False), flush=True)


def command(args, stdin=None):
    # The Aliyun host runs this script with its system Python 3.6.8.
    result = subprocess.run(
        args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", timeout=120,
    )
    check(result.returncode == 0, f"{args[0]} command failed")
    return result.stdout.strip()


def api(method, path, token=None, payload=None, ok=(200,), request_id=None, file_text=None):
    headers = {}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    if file_text is not None:
        boundary = uuid4().hex
        headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                'filename="phase7-qa.txt"\r\nContent-Type: text/plain\r\n\r\n'
                f'{file_text}\r\n--{boundary}--\r\n').encode()
    if token:
        headers["Authorization"] = "Bearer " + token
    if request_id:
        headers.update({"X-Request-ID": request_id, "Idempotency-Key": request_id})
    try:
        response = HTTP.open(Request(ORIGIN + path, data=body, method=method, headers=headers),
                             timeout=150)
    except HTTPError as exc:
        response = exc
    with response:
        response_id = response.headers.get("X-Request-ID", "")
        check(response.status in ok, f"{method} {path} HTTP {response.status} "
              f"request {response_id[:8]}")
        if response.status >= 400:
            return None
        raw = response.read()
        return json.loads(raw) if raw else {}


def wait(label, fn, timeout=240):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(2)
    raise RuntimeError(f"Timeout waiting for {label}")


def private_json(path):
    check(not path.is_symlink() and stat.S_ISREG(path.stat().st_mode)
          and not path.stat().st_mode & 0o077, f"{path.name} must be private (mode 0600)")
    return json.loads(path.read_text())


def qa_accounts():
    path = Path(".phase7-qa-accounts.json")
    if not path.exists():
        data = [
            {"email": f"phase7-{uuid4().hex}@example.com", "password": secrets.token_urlsafe(32),
             "persona_marker": "Q" + secrets.token_hex(4).upper(),
             "fact_marker": "S" + secrets.token_hex(4).upper()}
            for _ in range(2)
        ]
        with path.open("x") as handle:
            json.dump(data, handle)
    return private_json(path)


def make_fixture(actor, byok):
    """Use the existing TXT ingestion / active-index workflow with synthetic QA facts."""
    token = session(actor)
    question = "验收站的交接封签编号是什么？"
    actor["question"] = question
    bases = api("GET", "/knowledge-bases", token)
    kb = next((b for b in bases if b["name"] == "Phase 7 QA"), None)
    if not kb:
        embeddings = api("GET", "/platform/embedding-models", token)
        embedding = next(m for m in embeddings if m["dimensions"] == 1536)
        kb = api("POST", "/knowledge-bases", token,
                 {"name": "Phase 7 QA", "platform_embedding_model_id": embedding["id"]}, (201,))
    docs = "/knowledge-bases/" + kb["id"] + "/documents"
    doc = api("POST", docs + "/upload", token, ok=(202,),
              file_text=f"验收站交接规范\n{question}\n交接封签编号为{actor['fact_marker']}。")
    actor["document_id"] = doc["id"]

    def indexed():
        row = next(d for d in api("GET", docs, token) if d["id"] == doc["id"])
        check(row["status"] != "failed", "QA document indexing failed")
        return row["status"] == "ready" and row["active_index_version"] > 0

    wait("QA document active index", indexed)
    slug = "phase-seven-" + actor["source"]
    personas = api("GET", "/personas", token)
    persona = next((p for p in personas if p["slug"] == slug), None)
    if not persona:
        if byok:
            providers = api("GET", "/model-providers", token)
            provider = next((p for p in providers if p["name"] == "Phase 7 QA"), None)
            if not provider:
                provider = api("POST", "/model-providers", token, {
                    "name": "Phase 7 QA", "base_url": byok["base_url"], "api_key": byok["api_key"],
                    "provider_type": "openai_compatible",
                }, (201,))
            model = {"provider_id": provider["id"], "model_name": byok["model_name"]}
        else:
            models = api("GET", "/platform/models", token)
            check(models, "No eligible platform model")
            chosen = next((m for m in models if "flash" in m["model_name"].lower()), models[0])
            model = {"platform_model_id": chosen["id"]}
        persona = api("POST", "/personas", token, {
            "name": "Phase 7 QA", "slug": slug, "model_source": actor["source"], **model,
            "system_prompt": f"每次回复以 {actor['persona_marker']} 开头，依据知识库回答。",
            "knowledge_base_ids": [kb["id"]], "temperature": 0.1, "max_tokens": 512,
        }, (201,))
    actor["persona_id"] = persona["id"]


def session(actor):
    if actor["expires"] < time.monotonic() + 90:
        auth = api("POST", "/auth/refresh", payload={"refresh_token": actor["refresh_token"]})
        check(auth["tenant"]["id"] == actor["tenant"], "Refreshed session changed tenant")
        actor.update(token=auth["access_token"], refresh_token=auth["refresh_token"],
                     expires=time.monotonic() + auth["expires_in"])
    return actor["token"]


def fixtures():
    path = Path(".phase7-acceptance.json")
    fixed = path.exists()
    data = private_json(path) if fixed else qa_accounts()
    key_file = Path(".phase7-byok.json")
    byok = private_json(key_file) if not fixed and key_file.exists() else None
    check(isinstance(data, list) and len(data) == 2, "Two test tenants required")
    for index, actor in enumerate(data):
        login = {field: actor[field] for field in ("email", "password")}
        auth = api("POST", "/auth/login", payload=login, ok=(200,) if fixed else (200, 401))
        if auth is None:
            auth = api("POST", "/auth/register", payload={
                **login, "workspace_name": "Phase 7 staging QA", "display_name": "Phase 7 QA"
            }, ok=(201,))
        actor.update(token=auth["access_token"], tenant=auth["tenant"]["id"],
                     refresh_token=auth["refresh_token"], expires=time.monotonic() + auth["expires_in"])
        actor["source"] = "byok" if index and (byok or fixed) else "platform"
        if not fixed:
            make_fixture(actor, byok if index else None)
        persona = api("GET", "/personas/" + str(UUID(actor["persona_id"])), session(actor))
        check(persona["model_source"] == actor["source"], "Fixture model source mismatch")
        actor["knowledge_base_ids"] = persona["knowledge_base_ids"]
        for key in ("fact_marker", "persona_marker"):
            check(actor[key] and actor[key] not in actor["question"], "Question reveals marker")
    for key in ("tenant", "persona_id", "document_id", "persona_marker", "fact_marker"):
        check(data[0][key] != data[1][key], f"Test tenants share {key}")
    return data


def bot_path(actor):
    return "/bot-instances/" + actor["bot"]


def state(actor, expected, previous=None):
    def ready():
        row = api("GET", bot_path(actor) + "/status", session(actor))
        check(row["actual_state"] != "failed", "Runtime failed " + str(row["last_error_code"]))
        if row["actual_state"] != expected:
            return False
        return expected != "running" or (row["last_heartbeat_at"] and
                                        row["last_heartbeat_at"] != previous)
    wait("instance " + expected, ready)


def inspect_bot(actor, image_id, api_container):
    name = "supernova-astrbot-" + UUID(actor["bot"]).hex
    info = json.loads(command(["docker", "inspect", name]))[0]
    labels = info["Config"]["Labels"]
    check(labels["com.supernova.bot_instance_id"] == actor["bot"]
          and labels["com.supernova.tenant_id"] == actor["tenant"], "Instance ownership")
    hc = info["HostConfig"]
    check(hc["Memory"] > 0 and hc["NanoCpus"] > 0 and hc["PidsLimit"] > 0 and
          hc["ReadonlyRootfs"] and not hc["Privileged"] and "ALL" in hc["CapDrop"]
          and any("no-new-privileges" in opt for opt in hc["SecurityOpt"])
          and info["Config"]["User"].split(":")[0] not in ("", "0", "root"), "Runtime limits")
    check(info["Image"] == image_id, "Runtime image differs from release manifest")
    mounts = {m["Destination"]: m for m in info["Mounts"]}
    check("/var/run/docker.sock" not in mounts and not mounts["/etc/supernova"]["RW"]
          and not mounts["/var/lib/astrbot"]["RW"] and "size=" in hc["Tmpfs"]["/tmp"],
          "Unsafe runtime mounts")
    networks = list(info["NetworkSettings"]["Networks"])
    check(len(networks) == 1, "Unexpected runtime network")
    network = json.loads(command(["docker", "network", "inspect", networks[0]]))[0]
    check(network["Internal"] and set(network["Containers"]) == {info["Id"], api_container},
          "Runtime network is not exclusive to this bot and its gateway")
    return name, networks[0], mounts["/var/lib/astrbot"]["Source"], mounts["/etc/supernova"]["Source"]


def usage(actor, request_id):
    # Values used in SQL are parsed UUIDs. Count all records for the newly created instance,
    # including a replay that may accidentally have been recorded with a different request ID.
    bot = UUID(actor["bot"])
    tenant = UUID(actor["tenant"])
    persona = UUID(actor["persona_id"])
    rid = UUID(request_id)
    sql = f"""
    SELECT json_build_object(
      'count', (SELECT count(*) FROM usage_records WHERE bot_instance_id='{bot}'),
      'request_count', (SELECT count(*) FROM usage_records WHERE request_id='{rid}'),
      'source', u.model_source,
      'tokens', u.total_tokens, 'state', r.state, 'code', e.resource_code,
      'rated', i.state, 'units', e.quantity_units, 'event_tenant', e.tenant_id,
      'live', EXISTS (SELECT 1 FROM billing_ledger_transactions l
                      WHERE l.reference_id=e.id::text AND l.mode='live'))
    FROM usage_records u JOIN billing_reservations r ON r.usage_record_id=u.id
      JOIN billing_usage_events e ON e.source_usage_record_id=u.id AND e.reservation_id=r.id
      JOIN billing_rated_items i ON i.usage_event_id=e.id
    WHERE u.tenant_id='{tenant}' AND u.bot_instance_id='{bot}' AND u.persona_id='{persona}'
      AND u.request_id='{rid}' AND u.status='succeeded' AND r.tenant_id=u.tenant_id;
    """
    out = command([*PROJECT, "exec", "-T", "postgres", "sh", "-c",
                   'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'], sql)
    rows = [json.loads(line) for line in out.splitlines()]
    source = actor["source"]
    check(rows and all(r["count"] == 1 and r["request_count"] == 1 and not r["live"] and r["state"] == "settled" and
          r["tokens"] > 0 and r["event_tenant"] == str(tenant) and r["source"] == source
          for r in rows), "Shadow attribution, settlement, usage count or tokens mismatch")
    codes = {row["code"]: row for row in rows}
    expected = {"api_requests", source + "_input_tokens", source + "_output_tokens"}
    if source == "platform":
        expected.add("platform_model_requests")
    check(len(codes) == len(rows) and set(codes) == expected and codes["api_requests"]["units"] == 1,
          "Unexpected shadow usage events")
    check(all(codes[source + suffix]["rated"] == ("shadow" if source == "platform" else "unmetered")
              for suffix in ("_input_tokens", "_output_tokens")), "Unexpected token rating")
    report("persona, published citation and single shadow usage", source=source,
           request_id=request_id[:8] + "…", events=sorted(codes), usage_count=1)


def heartbeat_token(actor):
    # Docker stdout is captured in memory. The token never enters the shell or process argv.
    return json.loads(command(["docker", "exec", actor["container"], "cat",
                               "/etc/supernova/runtime-credentials.json"]))["runtime.heartbeat"]


def heartbeat(actor, token, expected):
    raw = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    check(claims["exp"] > time.time(), "Cannot prove revocation with expired JWT")
    api("POST", "/internal/runtime/v1/heartbeat", token, {
        "state": "running", "config_version": actor["config_version"],
        "runtime_version": actor["runtime_version"]
    }, (expected,))


def stop_and_remove(actor):
    api("DELETE", bot_path(actor), session(actor), ok=(202, 404))
    wait("instance deletion", lambda: api("GET", bot_path(actor), session(actor),
                                          ok=(200, 404)) is None)


def check_restarts(actor):
    path = bot_path(actor)
    api("POST", path + "/stop", session(actor), ok=(202,))
    state(actor, "stopped")
    api("POST", path + "/start", session(actor), ok=(202,))
    state(actor, "running")
    old = heartbeat_token(actor)
    heartbeat(actor, old, 200)
    started = command(["docker", "inspect", "--format", "{{.State.StartedAt}}", actor["container"]])
    before = api("GET", path + "/status", session(actor))["last_heartbeat_at"]
    api("POST", path + "/restart", session(actor), ok=(202,))
    wait("actual runtime restart", lambda: command([
        "docker", "inspect", "--format", "{{.State.StartedAt}}", actor["container"]]) != started)
    state(actor, "running", before)
    fresh = heartbeat_token(actor)
    check(old != fresh, "Credential did not rotate on restart")
    heartbeat(actor, old, 401)
    heartbeat(actor, fresh, 200)
    api("GET", path + "/logs", session(actor))


def check_reply(actor, other, browser):
    rid = str(uuid4())
    def chat():
        return api("POST", bot_path(actor) + "/chat", session(actor),
                   {"message": actor["question"]}, request_id=rid)
    if browser:
        result = browser_call("chat", actor, bot=actor["bot"], message=actor["question"])
        rid = str(UUID(result["request_id"]))
    else:
        result = chat()
    check(result["request_id"] == rid and actor["persona_marker"] in result["reply"]
          and actor["fact_marker"] in result["reply"]
          and other["persona_marker"] not in result["reply"]
          and other["fact_marker"] not in result["reply"], "Unexpected Persona or knowledge")
    documents = {c["document_id"] for c in result["citations"]}
    check(actor["document_id"] in documents and other["document_id"] not in documents,
          "Published citation mismatch")
    for cite in result["citations"]:
        check(cite["knowledge_base_id"] in actor["knowledge_base_ids"], "Unbound KB citation")
        kb, document = UUID(cite["knowledge_base_id"]), UUID(cite["document_id"])
        path = f"/knowledge-bases/{kb}/documents/{document}/chunks"
        query = {"limit": 50}
        offset = 0
        while True:
            page = api("GET", path + "?" + urlencode(query), session(actor))
            if cite.get("document_index_version") is not None:
                check(page["document_index_version"] == cite["document_index_version"],
                      "Stale document version in citation")
            if cite.get("index_release_id") is not None:
                check(page["active_release_id"] == cite["index_release_id"], "Stale index release")
            if any(chunk["id"] == cite["chunk_id"] for chunk in page["items"]):
                break
            check(page["has_more"] and page["items"], "Cited chunk absent from published index")
            offset += len(page["items"])
            query.update(offset=offset, snapshot=page["snapshot"])
    again = chat()
    check(all(again[k] == result[k] for k in ("reply", "request_id", "citations")), "Replay changed")
    usage(actor, rid)


def browser_call(action, actor, **params):
    # This private SSH protocol is consumed by the CI driver; see handshake below.
    task = dict(action=action, tenant=actor["tenant"], token=session(actor), **params)
    print(json.dumps({"browser_task": task}), flush=True)
    response = json.loads(sys.stdin.readline())
    check(response.get("ok") is True and isinstance(response.get("result"), dict),
          "Browser action failed: " + action)
    return response["result"]


def run(sha, browser=False):
    check(re.fullmatch("[a-f0-9]{40}", sha) and Path(".last_successful_tag").read_text().strip()
          == sha, "Deployment SHA mismatch")
    os.environ["SUPERNOVA_IMAGE_TAG"] = sha
    manifest = Path(".current-images.env")
    check(manifest.resolve() == Path("releases", sha + ".env").resolve(), "Wrong release manifest")
    refs = dict(line.split("=", 1) for line in manifest.read_text().splitlines())
    def image_id(key):
        ref = refs["SUPERNOVA_" + key + "_IMAGE"]
        check(re.fullmatch(r"macbook201808/supernova@sha256:[0-9a-f]{64}", ref),
              "Image requires digest")
        return command(["docker", "image", "inspect", "--format", "{{.Id}}", ref])
    runtime_image_id = image_id("ASTRBOT_RUNTIME")
    for service in ("api", "console", "runtime-manager"):
        cid = command([*PROJECT, "ps", "-q", service])
        image = command(["docker", "inspect", "--format", "{{.Image}}", cid])
        check(image == image_id("CONSOLE" if service == "console" else "API"),
              "Deployed " + service + " digest mismatch")
        if service == "api":
            api_container = command(["docker", "inspect", "--format", "{{.Id}}", cid])
    report("deployed image SHA", sha=sha)
    actors = fixtures()
    created = []
    try:
        for actor in actors:
            payload = {"name": "Phase 7 QA " + uuid4().hex, "persona_id": actor["persona_id"]}
            actor["qa_name"] = payload["name"]
            created.append(actor)
            bot = (browser_call("create", actor, **payload) if browser else
                   api("POST", "/bot-instances", session(actor), payload, (201,)))
            check(bot["tenant_id"] == actor["tenant"] and bot["persona_id"] == actor["persona_id"]
                  and bot["name"] == payload["name"], "Created instance binding mismatch")
            actor.update(bot=str(UUID(bot["id"])), runtime_version=bot["runtime_version"],
                         config_version=bot["config_version"])
            if browser:
                browser_call("start", actor, bot=actor["bot"])
            else:
                api("POST", bot_path(actor) + "/start", session(actor), ok=(202,))
        for actor, other in zip(actors, reversed(actors)):
            state(actor, "running")
            isolation = inspect_bot(actor, runtime_image_id, api_container)
            actor["container"], actor["network"], actor["data"], actor["config"] = isolation
            api("GET", bot_path(actor) + "/status", session(other), ok=(404,))
            api("POST", bot_path(actor) + "/chat", session(other), {"message": "ping"},
                (404,), str(uuid4()))
        for field in ("container", "network", "data", "config"):
            check(actors[0][field] != actors[1][field], f"Shared {field}")
        report("two running instances, resource limits and cross-tenant denial")
        fingerprint = ["docker", "inspect", "--format", "{{.Id}} {{.State.StartedAt}}"]
        for actor in actors:
            actor["fingerprint"] = command([*fingerprint, actor["container"]])
            actor["before"] = api("GET", bot_path(actor) + "/status", session(actor))["last_heartbeat_at"]
        command([*PROJECT, "restart", "runtime-manager"])
        for actor in actors:
            state(actor, "running", actor["before"])
            check(actor["fingerprint"] == command([*fingerprint, actor["container"]]),
                  "Manager restart replaced or restarted a healthy bot")
        for actor in actors:
            check_restarts(actor)
        report("manager recovery, stop/start/restart, live credential rotation")
        for actor, other in zip(actors, reversed(actors)):
            check_reply(actor, other, browser)
        for actor in actors:
            fresh = heartbeat_token(actor)
            heartbeat(actor, fresh, 200)
            stop_and_remove(actor)
            heartbeat(actor, fresh, 401)
            check(not Path(actor["config"]).exists() and not Path(actor["data"]).exists(),
                  "Runtime directories remain after deletion")
            networks = command(["docker", "network", "ls", "--format", "{{.Name}}"]).splitlines()
            check(actor["network"] not in networks, "Runtime network remains after deletion")
            names = command(["docker", "ps", "-a", "--format", "{{.Names}}"]).splitlines()
            check(actor["container"] not in names, "Runtime container remains after deletion")
            created.remove(actor)
        report("deletion and revocation of unexpired credentials")
    finally:
        errors = []
        for actor in created:
            try:
                if "bot" not in actor:
                    # The UI may have observed a disconnect after a successful creation.
                    matches = [b["id"] for b in api("GET", "/bot-instances", session(actor))
                               if b["name"] == actor["qa_name"] and b["persona_id"] == actor["persona_id"]]
                    if not matches:
                        continue
                    check(len(matches) == 1, "Ambiguous QA instance cleanup")
                    actor["bot"] = matches[0]
                stop_and_remove(actor)
            except (RuntimeError, OSError, ValueError):
                errors.append(actor.get("bot", actor["qa_name"]))
        check(not errors, "Cleanup incomplete for QA bot IDs " + ", ".join(errors))
    if actors[1]["source"] != "byok":
        report("BYOK", status="NOT RUN", reason="dedicated QA BYOK credential missing")
        return 3
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        with open(".deploy-staging.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            check(len(sys.argv) in (2, 3), "Usage: accept-phase7.py <SHA> [--browser]")
            browser = len(sys.argv) == 3
            if browser:
                check(sys.argv[2] == "--browser" and not sys.stdin.isatty() and not sys.stdout.isatty(),
                      "Browser mode requires the CI driver")
                check(json.loads(sys.stdin.readline()) == {"browser_driver_ready": True},
                      "Browser driver handshake failed")
            sys.exit(run(sys.argv[1], browser))
    except (RuntimeError, OSError, ValueError, KeyError, IndexError, StopIteration, subprocess.TimeoutExpired) as exc:
        report("acceptance failed", error=str(exc) if type(exc) is RuntimeError else type(exc).__name__)
        sys.exit(1)
