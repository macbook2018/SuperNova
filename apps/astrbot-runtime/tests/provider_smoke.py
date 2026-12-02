"""Exercise the running pinned AstrBot image with a loopback-only gateway double."""

import hashlib
import hmac
import json
import os
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


def main():
    config = json.loads(Path(os.environ["SUPERNOVA_RUNTIME_CONFIG"]).read_bytes())
    credentials = json.loads(Path(config["gateway"]["credential_ref"]).read_bytes())
    request_id = str(uuid4())
    message = "Which fixture was published?"
    answer = f"The published fixture is {uuid4().hex}."
    citations = [
        {
            "index": 1,
            "knowledge_base_id": str(uuid4()),
            "knowledge_base_name": "Test",
            "document_id": str(uuid4()),
            "document_name": "Published fixture",
            "chunk_id": str(uuid4()),
            "snippet": answer,
            "score": 1.0,
        }
    ]
    observed = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/internal/runtime/v1/chat/completions":
                observed.append(
                    (
                        self.headers.get("X-Request-ID"),
                        self.headers.get("Idempotency-Key"),
                        self.headers.get("Authorization")
                        == "Bearer " + credentials["chat.completions"],
                        payload["model"],
                        payload["messages"],
                    )
                )
                response = {
                    "id": "chatcmpl-ci-smoke",
                    "object": "chat.completion",
                    "created": 1,
                    "model": config["gateway"]["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": answer,
                            },
                        }
                    ],
                    "supernova": {"citations": citations},
                }
            elif self.path == "/internal/runtime/v1/heartbeat":
                response = {"ok": True}
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            body = json.dumps(response).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    raw = json.dumps({"message": message}).encode()
    timestamp = str(int(time.time()))
    signed = f"{timestamp}\n{request_id}\n{hashlib.sha256(raw).hexdigest()}".encode()
    signature = hmac.new(
        bytes.fromhex(credentials["ingress_key"]), signed, hashlib.sha256
    )

    def dispatch(digest):
        headers = {
            "Content-Type": "application/json",
            "X-Request-ID": request_id,
            "Idempotency-Key": request_id,
            "X-SuperNova-Timestamp": timestamp,
            "X-SuperNova-Signature": digest,
        }
        req = Request("http://127.0.0.1:6188/chat", data=raw, headers=headers)
        with build_opener(ProxyHandler({})).open(req, timeout=30) as response:
            return json.load(response)

    with ThreadingHTTPServer(("127.0.0.1", 19881), Gateway) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            try:
                dispatch("0" * 64)
            except HTTPError as exc:
                assert exc.code == HTTPStatus.UNAUTHORIZED
            else:
                raise AssertionError("Unsigned dispatch reached AstrBot")
            assert not observed
            for _ in range(2):
                assert dispatch(signature.hexdigest()) == {
                    "reply": answer,
                    "request_id": request_id,
                    "citations": citations,
                }
        finally:
            server.shutdown()
            thread.join()
    expected = (
        request_id,
        request_id,
        True,
        config["gateway"]["model"],
        [
            {"role": "user", "content": message},
        ],
    )
    assert observed == [expected, expected], (
        "AstrBot provider or bridge changed request identity"
    )
    print(
        "Signed AstrBot provider dispatch, retry identity and citation round trip passed"
    )


if __name__ == "__main__":
    main()
