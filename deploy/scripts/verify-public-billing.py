"""Read the public OpenAPI contract over TLS. Never invoke a money-moving endpoint."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from openapi_spec_validator import validate

ROUTES = (("/billing/plans", "get"), ("/billing/orders", "post"),
          ("/billing/orders/{order_id}/refunds", "post"),
          ("/admin/billing/payment-reconciliations", "get"))
TRANSIENT_CURL = {5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 92}
TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504}
ATTEMPTS = 3


def document_result(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON member")
        return obj
    try:
        spec = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
            raise ValueError("missing paths object")
        if not re.fullmatch(r"3\.(0|1)\.\d+", str(spec.get("openapi"))):
            raise ValueError("unsupported OpenAPI version")
        # This service exports a self-contained document. Validation stays offline.
        pending = [spec]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                if "$ref" in node and not str(node["$ref"]).startswith("#/"):
                    raise ValueError("non-local schema reference")
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
        validate(spec)
    except Exception as exc:
        print(f"public_check result=invalid_openapi error={type(exc).__name__}", flush=True)
        return "invalid_openapi"
    failures = []
    for path, method in ROUTES:
        operations = spec["paths"].get(path)
        if operations is None:
            status = "route_missing"
        elif method not in operations:
            status = "method_mismatch"
        else:
            status = "ok"
        print(f"public_route method={method.upper()} path={path} result={status}", flush=True)
        if status != "ok" and status not in failures:
            failures.append(status)
    return "+".join(failures) if failures else "verified"


def finish(status, attempts):
    if destination := os.getenv("GITHUB_OUTPUT"):
        with open(destination, "a", encoding="utf-8") as output:
            print(f"result={status}", f"attempts={attempts}", sep="\n", file=output)
    return status == "verified"


def verify(origin, *, sleep=time.sleep):
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.username or url.password or (
        url.path not in ("", "/") or url.query or url.fragment
    ):
        raise ValueError("Expected the HTTPS Staging API origin")
    with tempfile.TemporaryDirectory() as temp:
        output = Path(temp) / "openapi.json"
        for attempt in range(1, ATTEMPTS + 1):
            result = subprocess.run(
                ["curl", "--disable", "--proto", "=https", "--silent", "--show-error",
                 "--connect-timeout", "5", "--max-time", "15", "--max-filesize", "8388608",
                 "--output", str(output), "--write-out", "%{http_code}",
                 origin.rstrip("/") + "/openapi.json"],
                capture_output=True, check=False,
            )
            http = result.stdout.decode("ascii", errors="replace")
            retry = False
            if result.returncode:
                retry = result.returncode in TRANSIENT_CURL
                status = "transient_transport" if retry else "transport_failed"
            elif http != "200":
                retry = http.isdigit() and int(http) in TRANSIENT_HTTP
                status = "transient_http" if retry else "http_failed"
            else:
                status = document_result(output.read_bytes())
            print(f"public_check attempt={attempt}/{ATTEMPTS} result={status} "
                  f"curl={result.returncode} http={http}", flush=True)
            if not retry:
                return finish(status, attempt)
            if attempt < ATTEMPTS:
                sleep(attempt * 2)
        print("public_check result=retries_exhausted", flush=True)
        return finish("retries_exhausted", ATTEMPTS)


if __name__ == "__main__":
    sys.exit(0 if verify(sys.argv[1]) else 1)
