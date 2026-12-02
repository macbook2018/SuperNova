"""WeCom customer service callback envelope and fixed-origin API client."""

import base64
import hashlib
import hmac
import http.client
import json
import struct
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode
from xml.etree import ElementTree

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class CallbackError(ValueError):
    pass


@dataclass(frozen=True)
class Credentials:
    corp_id: str
    app_secret: str = field(repr=False)
    token: str = field(repr=False)
    encoding_aes_key: str = field(repr=False)


def parse_xml(data: bytes):
    try:
        document = data.decode("utf-8")
        if len(data) > 32768 or "<!DOCTYPE" in document.upper() or "\0" in document:
            raise CallbackError()
        root = ElementTree.fromstring(document)
        if root.tag != "xml":
            raise CallbackError()
        return root
    except (ValueError, ElementTree.ParseError):
        raise CallbackError() from None


def decrypt_callback(
    config: Credentials, signature: str, timestamp: str, nonce: str, ciphertext: str
) -> bytes:
    try:
        parts = (config.token, timestamp, nonce, ciphertext)
        expected = hashlib.sha1("".join(sorted(parts)).encode("utf-8")).hexdigest()
        if (
            not nonce
            or len(nonce) > 256
            or len(ciphertext) > 32768
            or not hmac.compare_digest(signature, expected)
            or abs(time.time() - int(timestamp)) > 300
        ):
            raise CallbackError()
        key = base64.b64decode(config.encoding_aes_key + "=", validate=True)
        decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
        raw = decryptor.update(base64.b64decode(ciphertext, validate=True)) + decryptor.finalize()
        unpadder = padding.PKCS7(256).unpadder()
        plain = unpadder.update(raw) + unpadder.finalize()
        length = struct.unpack("!I", plain[16:20])[0]
        if length == 0 or plain[20 + length :] != config.corp_id.encode("utf-8"):
            raise CallbackError()
        return plain[20 : 20 + length]
    except (ValueError, TypeError, struct.error):
        raise CallbackError() from None


class ProviderError(Exception):
    def __init__(self, code: str, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class WeComClient:
    def __init__(self):
        self.tokens = {}

    @staticmethod
    def request(path: str, params: dict, payload: dict | None = None):
        # http.client has no automatic request-URL logging. Both credential endpoints
        # require secrets in the query string; never follow redirects or log these URLs.
        conn = http.client.HTTPSConnection("qyapi.weixin.qq.com", timeout=8)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
            conn.request(
                "POST" if body is not None else "GET",
                "/cgi-bin/" + path + "?" + urlencode(params),
                body,
                {"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ProviderError(
                    f"wecom_http_{response.status}",
                    response.status == 429 or response.status >= 500,
                )
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ProviderError("wecom_response_too_large")
            value = json.loads(raw)
            if not isinstance(value, dict) or not isinstance(value.get("errcode"), int):
                raise ProviderError("wecom_invalid_response", True)
            code = value["errcode"]
            if code:
                raise ProviderError(f"wecom_{code}", code in {-1, 45009, 42001, 40014})
            return value
        except (OSError, http.client.HTTPException, ValueError):
            raise ProviderError("wecom_transport_error", True) from None
        finally:
            conn.close()

    def call(self, config: Credentials, path: str, payload: dict):
        key = (config.corp_id, hashlib.sha256(config.app_secret.encode()).digest())
        now = time.monotonic()
        if key not in self.tokens or self.tokens[key][1] <= now:
            token = self.request(
                "gettoken", {"corpid": config.corp_id, "corpsecret": config.app_secret}
            )
            if not isinstance(token.get("access_token"), str) or not token["access_token"]:
                raise ProviderError("wecom_token_missing")
            ttl = token.get("expires_in")
            if type(ttl) is not int or ttl <= 0:
                raise ProviderError("wecom_invalid_token_lifetime", True)
            self.tokens = {k: v for k, v in self.tokens.items() if v[1] > now}
            self.tokens[key] = (token["access_token"], now + max(1, ttl - 120))
        try:
            return self.request("kf/" + path, {"access_token": self.tokens[key][0]}, payload)
        except ProviderError as exc:
            if exc.code in {"wecom_42001", "wecom_40014"}:
                self.tokens.pop(key, None)
            raise
