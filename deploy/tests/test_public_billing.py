"""Exercise the production verifier against a local TLS server and controlled contracts."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "scripts/verify-public-billing.py"
spec = importlib.util.spec_from_file_location("public_billing", script)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


def document():
    paths = {}
    for path, method in verifier.ROUTES:
        op = {"responses": {"200": {"description": "OK"}}}
        if "{order_id}" in path:
            op["parameters"] = [{"name": "order_id", "in": "path", "required": True,
                                 "schema": {"type": "string"}}]
        paths[path] = {method: op}
    return {"openapi": "3.1.0", "info": {"title": "Controlled merchant", "version": "1"},
            "paths": paths}


class PublicBillingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.ca = str(Path(cls.temp.name) / "cert.pem")
        key = str(Path(cls.temp.name) / "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cls.ca], check=True, capture_output=True)
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                cls.requests.append(self.path)
                response = cls.sequence.pop(0)
                if response is None:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                code, body = response
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cls.ca, key)
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def run_case(self, sequence, trusted=True):
        type(self).sequence = list(sequence)
        type(self).requests = []
        result_file = Path(self.temp.name) / "result.txt"
        result_file.write_text("")
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "GITHUB_OUTPUT": str(result_file),
                                     "CURL_CA_BUNDLE":
                                     self.ca if trusted else "/etc/ssl/certs/ca-certificates.crt"}):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                success = verifier.verify(f"https://127.0.0.1:{self.server.server_port}",
                                          sleep=lambda _: None)
        self.summary = dict(line.split("=", 1) for line in result_file.read_text().splitlines())
        self.assertEqual(self.requests, ["/openapi.json"] * len(self.requests))
        return success, output.getvalue()

    def test_first_disconnect_recovers_and_reports_every_method(self):
        ok, log = self.run_case([None, (200, json.dumps(document()).encode())])
        self.assertTrue(ok)
        self.assertEqual(len(self.requests), 2)
        self.assertIn("result=transient_transport", log)
        self.assertIn("attempt=2/3 result=verified", log)
        self.assertEqual(self.summary, {"attempts":"2", "result":"verified"})
        self.assertEqual(log.count("public_route method="), 4)

    def test_exhausted_disconnects(self):
        ok, log = self.run_case([None] * 3)
        self.assertFalse(ok)
        self.assertEqual(len(self.requests), 3)
        self.assertIn("result=retries_exhausted", log)
        self.assertEqual(self.summary, {"attempts":"3", "result":"retries_exhausted"})

    def test_missing_path_and_wrong_method(self):
        for method_error in (False, True):
            with self.subTest(method_error=method_error):
                doc = document()
                path = "/billing/orders/{order_id}/refunds"
                op = doc["paths"].pop(path)
                if method_error:
                    doc["paths"][path] = {"get": copy.deepcopy(op["post"])}
                ok, log = self.run_case([(200, json.dumps(doc).encode())])
                self.assertFalse(ok)
                expected = "method_mismatch" if method_error else "route_missing"
                self.assertIn(expected, log)
                self.assertEqual(self.summary, {"attempts":"1", "result":expected})
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(log.count("public_route method="), 4)

    def test_invalid_openapi_and_permanent_tls_error_are_not_retried(self):
        for body in (b"not JSON", json.dumps({**document(), "info": {}}).encode()):
            ok, log = self.run_case([(200, body)])
            self.assertFalse(ok)
            self.assertIn("invalid_openapi", log)
            self.assertEqual(len(self.requests), 1)
        ok, log = self.run_case([], trusted=False)
        self.assertFalse(ok)
        self.assertIn("result=transport_failed curl=60", log)
        self.assertFalse(self.requests)
