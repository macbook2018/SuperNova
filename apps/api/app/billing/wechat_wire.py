"""Offline wire codec for direct-merchant WeChat Pay Native v3 (public-key mode)."""

import base64
import json
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import ip_address
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.billing.payment_provider import ProviderEvent

_SIGNATURE_TYPE = "WECHATPAY2-SHA256-RSA2048"
_REFUNDS = "/v3/refund/domestic/refunds"


@dataclass(frozen=True)
class SignedRequest:
    method: str
    path: str  # Encoded request target, including the query string used in the signature.
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


def _amount(value: int, currency: str) -> int:
    if currency != "CNY" or type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError("expected positive integer CNY fen within the ledger range")
    return value


def _refund_amount(total: int, refund: int, currency: str) -> dict:
    if _amount(refund, currency) > _amount(total, currency):
        raise ValueError("refund exceeds original order total")
    return {"total": total, "refund": refund, "currency": currency}


def _notify_url(value: str, max_length: int) -> str:
    url = urlsplit(value)
    host = url.hostname or ""
    try:
        private_address = not ip_address(host).is_global
    except ValueError:
        private_address = host == "localhost" or host.endswith(".localhost")
    if (
        url.scheme != "https"
        or not host
        or private_address
        or url.port == 0
        or not url.path.strip("/")
        or url.username is not None
        or url.password is not None
        or "?" in value
        or "#" in value
        or len(value) > max_length
        or re.search(r"[\s\x00-\x1f\x7f\\]", value)
    ):
        raise ValueError("expected an HTTPS callback URL with a path and no query or fragment")
    return value


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected a WeChat JSON object")
    return value


def _json_object(raw: bytes) -> dict:
    def unique_fields(pairs: list) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate WeChat JSON field")
        return result

    return _object(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields))


def _match(obj: dict, **expected) -> None:
    for key, value in expected.items():
        actual = obj.get(key)
        if type(actual) is not type(value) or actual != value:
            raise ValueError(f"WeChat field mismatch: {key}")


def _id(obj: dict, key: str, limit: int) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value) or len(value) > limit:
        raise ValueError(f"invalid WeChat identifier: {key}")
    return value


def _event_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing WeChat event time")
    occurred = datetime.fromisoformat(value)
    if occurred.tzinfo is None:
        raise ValueError("expected timezone in WeChat event time")
    return occurred.astimezone(UTC)


class WeChatNative:
    def __init__(
        self,
        mch_id: str,
        app_id: str,
        cert_serial: str,
        merchant_private_key_pem: bytes,
        platform_key_id: str,
        platform_public_key_pem: bytes,
        api_v3_key: bytes,
    ) -> None:
        if not re.fullmatch(r"[0-9]{1,32}", mch_id) or not re.fullmatch(
            r"[A-Za-z0-9]{1,32}", app_id
        ):
            raise ValueError("invalid WeChat merchant or app ID")
        if not re.fullmatch(r"[A-Fa-f0-9]{1,64}", cert_serial):
            raise ValueError("invalid merchant API certificate serial")
        if not re.fullmatch(r"PUB_KEY_ID_[0-9]+", platform_key_id):
            raise ValueError("invalid WeChat Pay public-key ID")
        merchant_key = serialization.load_pem_private_key(merchant_private_key_pem, password=None)
        platform_key = serialization.load_pem_public_key(platform_public_key_pem)
        if not isinstance(merchant_key, rsa.RSAPrivateKey) or merchant_key.key_size != 2048:
            raise ValueError("expected a 2048-bit RSA merchant private key")
        if not isinstance(platform_key, rsa.RSAPublicKey) or platform_key.key_size != 2048:
            raise ValueError("expected a 2048-bit RSA WeChat public key")
        if platform_key.public_numbers() == merchant_key.public_key().public_numbers():
            raise ValueError("WeChat platform and merchant keys must be distinct")
        if not isinstance(api_v3_key, bytes) or len(api_v3_key) != 32:
            raise ValueError("expected a 32-byte APIv3 key")
        self.mch_id = mch_id
        self.app_id = app_id
        self.cert_serial = cert_serial.upper()
        self.platform_key_id = platform_key_id
        self._merchant_key = merchant_key
        self._platform_key = platform_key
        self._aead = AESGCM(api_v3_key)

    def _prepare(self, method: str, path: str, payload: dict | None = None) -> SignedRequest:
        body = (
            b""
            if payload is None
            else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        )
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        prefix = f"{method}\n{path}\n{timestamp}\n{nonce}\n".encode("ascii")
        signature = self._merchant_key.sign(
            prefix + body + b"\n", padding.PKCS1v15(), hashes.SHA256()
        )
        authorization = (
            f'{_SIGNATURE_TYPE} mchid="{self.mch_id}",nonce_str="{nonce}",'
            f'timestamp="{timestamp}",serial_no="{self.cert_serial}",'
            f'signature="{base64.b64encode(signature).decode("ascii")}"'
        )
        headers = {
            "Authorization": authorization,
            "Wechatpay-Serial": self.platform_key_id,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "SuperNova-WeChatPay/1",
        }
        return SignedRequest(method, path, headers, body)

    def prepare_purchase(
        self,
        order_id: UUID,
        amount_minor: int,
        description: str,
        notify_url: str,
        *,
        currency: str = "CNY",
    ) -> SignedRequest:
        if not isinstance(description, str) or not description.strip() or len(description) > 127:
            raise ValueError("expected a 1 to 127 character product description")
        return self._prepare(
            "POST",
            "/v3/pay/transactions/native",
            {
                "mchid": self.mch_id,
                "appid": self.app_id,
                "out_trade_no": order_id.hex,
                "description": description,
                "notify_url": _notify_url(notify_url, 255),
                "amount": {"total": _amount(amount_minor, currency), "currency": currency},
            },
        )

    def prepare_refund(
        self,
        order_id: UUID,
        refund_id: UUID,
        total_minor: int,
        amount_minor: int,
        notify_url: str,
        *,
        currency: str = "CNY",
    ) -> SignedRequest:
        return self._prepare(
            "POST",
            _REFUNDS,
            {
                "out_trade_no": order_id.hex,
                "out_refund_no": refund_id.hex,
                "notify_url": _notify_url(notify_url, 256),
                "amount": _refund_amount(total_minor, amount_minor, currency),
            },
        )

    def prepare_payment_query(self, order_id: UUID) -> SignedRequest:
        return self._prepare(
            "GET", f"/v3/pay/transactions/out-trade-no/{order_id.hex}?mchid={self.mch_id}"
        )

    def prepare_refund_query(self, refund_id: UUID) -> SignedRequest:
        return self._prepare("GET", f"{_REFUNDS}/{refund_id.hex}")

    def _verify_signature(self, raw_body: bytes, headers: Mapping[str, str]) -> None:
        if not isinstance(raw_body, bytes) or not 0 < len(raw_body) <= 16_384:
            raise ValueError("invalid WeChat notification size")
        fields = {}
        for key, value in headers.items():
            name = key.lower()
            if name.startswith("wechatpay-"):
                if name in fields or not isinstance(value, str):
                    raise ValueError("ambiguous WeChat signature headers")
                fields[name] = value
        timestamp = fields.get("wechatpay-timestamp", "")
        nonce = fields.get("wechatpay-nonce", "")
        if (
            fields.get("wechatpay-serial") != self.platform_key_id
            or fields.get("wechatpay-signature-type", _SIGNATURE_TYPE) != _SIGNATURE_TYPE
            or not re.fullmatch(r"[0-9]{1,12}", timestamp)
            or abs(int(time.time()) - int(timestamp)) > 300
            or not re.fullmatch(r"[!-~]{1,128}", nonce)
            or "," in nonce
        ):
            raise ValueError("invalid or stale WeChat signature headers")
        message = (
            timestamp.encode("ascii") + b"\n" + nonce.encode("ascii") + b"\n" + raw_body + b"\n"
        )
        try:
            signature = base64.b64decode(fields.get("wechatpay-signature", ""), validate=True)
            self._platform_key.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError):
            raise ValueError("invalid WeChat signature") from None

    def verified_json(self, raw_body: bytes, headers: Mapping[str, str]) -> dict:
        self._verify_signature(raw_body, headers)
        return _json_object(raw_body)

    def notification_order(self, raw_body: bytes, headers: Mapping[str, str]) -> UUID:
        _, txn = self._notification(raw_body, headers, "transaction")
        return UUID(_id(txn, "out_trade_no", 32))

    def notification_refund_ids(self, raw_body, headers):
        _, data = self._notification(raw_body, headers, "refund")
        return UUID(_id(data, "out_trade_no", 32)), UUID(_id(data, "out_refund_no", 64))

    def _notification(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        original_type: str,
    ) -> tuple[dict, dict]:
        self._verify_signature(raw_body, headers)
        envelope = _json_object(raw_body)
        _match(envelope, resource_type="encrypt-resource")
        resource = _object(envelope.get("resource"))
        _match(resource, original_type=original_type, algorithm="AEAD_AES_256_GCM")
        try:
            nonce = resource["nonce"].encode()
            if len(nonce) != 12:  # RFC 5116 AEAD_AES_256_GCM uses a 96-bit nonce.
                raise ValueError("invalid AES-GCM nonce")
            aad = resource.get("associated_data", "").encode()
            ciphertext = base64.b64decode(resource["ciphertext"], validate=True)
            plaintext = self._aead.decrypt(nonce, ciphertext, aad)
        except (AttributeError, InvalidTag, KeyError, TypeError, ValueError):
            raise ValueError("invalid encrypted WeChat resource") from None
        return envelope, _json_object(plaintext)

    def verify_payment(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        *,
        order_id: UUID,
        amount_minor: int,
        currency: str = "CNY",
        transaction_id: str | None = None,
    ) -> ProviderEvent:
        envelope, txn = self._notification(raw_body, headers, "transaction")
        _match(envelope, event_type="TRANSACTION.SUCCESS")
        return self.payment_event(
            txn, _id(envelope, "id", 36), order_id, amount_minor, currency, transaction_id
        )

    def payment_event(self, txn, event_id, order_id, amount_minor, currency, transaction_id=None):
        _match(
            txn,
            mchid=self.mch_id,
            appid=self.app_id,
            out_trade_no=order_id.hex,
            trade_type="NATIVE",
            trade_state="SUCCESS",
        )
        _match(_object(txn.get("amount")), total=_amount(amount_minor, currency), currency=currency)
        reference = _id(txn, "transaction_id", 32)
        if transaction_id is not None and reference != transaction_id:
            raise ValueError("WeChat original transaction mismatch")
        return ProviderEvent(
            event_id=event_id,
            kind="payment.succeeded",
            merchant_id=self.mch_id,
            order_id=order_id,
            amount_minor=amount_minor,
            currency=currency,
            provider_reference=reference,
            occurred_at=_event_time(txn.get("success_time")),
        )

    def verify_refund(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        *,
        order_id: UUID,
        refund_id: UUID,
        total_minor: int,
        amount_minor: int,
        transaction_id: str,
        currency: str = "CNY",
        provider_refund_id: str | None = None,
        allow_abnormal: bool = False,
    ) -> ProviderEvent | None:
        envelope, refund = self._notification(raw_body, headers, "refund")
        state = refund.get("refund_status")
        if state not in ("SUCCESS", "CLOSED") and not (allow_abnormal and state == "ABNORMAL"):
            raise ValueError("WeChat refund requires further reconciliation")
        _match(envelope, event_type=f"REFUND.{state}")
        _match(refund, mchid=self.mch_id, out_trade_no=order_id.hex, out_refund_no=refund_id.hex)
        if _id(refund, "transaction_id", 32) != transaction_id:
            raise ValueError("WeChat original transaction mismatch")
        reference = _id(refund, "refund_id", 32)
        if provider_refund_id is not None and reference != provider_refund_id:
            raise ValueError("WeChat refund reference mismatch")
        amounts = _refund_amount(total_minor, amount_minor, currency)
        # Domestic refund callbacks omit currency and appid. Bind to the original CNY transaction.
        reported = _object(refund.get("amount"))
        if "currency" not in reported:
            del amounts["currency"]
        _match(reported, **amounts)
        if "appid" in refund:
            _match(refund, appid=self.app_id)
        if state == "ABNORMAL":
            return None
        succeeded = state == "SUCCESS"
        return ProviderEvent(
            event_id=_id(envelope, "id", 36),
            kind="refund.succeeded" if succeeded else "refund.failed",
            merchant_id=self.mch_id,
            order_id=order_id,
            refund_id=refund_id,
            amount_minor=amount_minor,
            currency=currency,
            provider_reference=reference,
            occurred_at=_event_time(
                refund.get("success_time") if succeeded else envelope.get("create_time")
            ),
        )
