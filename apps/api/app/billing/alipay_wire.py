"""Alipay PC website payment in ordinary public-key mode. No transport or ledger writes."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.billing.payment_provider import ProviderEvent

_GATEWAYS = {
    "sandbox": "https://openapi-sandbox.dl.alipaydev.com/gateway.do",
    "production": "https://openapi.alipay.com/gateway.do",
}
_BEIJING = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_MAX_AMOUNT_MINOR = 10_000_000_000  # PC website payments allow up to 100,000,000 yuan.


def _wire_id(value: UUID) -> str:
    if not isinstance(value, UUID):
        raise ValueError("expected a UUID")
    return value.hex


def _yuan(amount_minor: int) -> str:
    if type(amount_minor) is not int or not 1 <= amount_minor <= _MAX_AMOUNT_MINOR:
        raise ValueError("invalid Alipay amount in fen")
    return f"{amount_minor // 100}.{amount_minor % 100:02}"


def _canonical(fields: dict[str, str]) -> bytes:
    return "&".join(f"{k}={fields[k]}" for k in sorted(fields)).encode("utf-8")


def _form(body: bytes) -> dict[str, str]:
    if not isinstance(body, bytes) or not 0 < len(body) <= 16_384:
        raise ValueError("invalid Alipay notification size")
    if re.search(rb"%(?![0-9A-Fa-f]{2})", body):
        raise ValueError("invalid Alipay form encoding")
    pairs = parse_qsl(
        body.decode("utf-8"),
        keep_blank_values=True,
        errors="strict",
        strict_parsing=True,
        max_num_fields=128,
    )
    fields: dict[str, str] = {}
    for name, value in pairs:
        if name in fields or not re.fullmatch(r"[a-zA-Z0-9_]+", name):
            raise ValueError("invalid or duplicate Alipay parameter name")
        # The signed format joins decoded fields with '&'. Disallow ambiguous boundaries.
        if re.search(r"&[a-zA-Z0-9_]+=", value) or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("ambiguous Alipay parameter value")
        fields[name] = value
    return fields


def _parse_time(value: str) -> datetime:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", value):
        raise ValueError("invalid Alipay timestamp")
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=_BEIJING).astimezone(UTC)


def _unique_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate Alipay response field")
    return fields


class AlipayPagePay:
    def __init__(
        self,
        app_id: str,
        seller_id: str,
        private_key_pem: bytes,
        alipay_public_key_pem: bytes,
        *,
        environment: Literal["sandbox", "production"] = "sandbox",
    ) -> None:
        if environment not in _GATEWAYS:
            raise ValueError("invalid Alipay environment")
        if not re.fullmatch(r"[0-9]{1,32}", app_id) or not re.fullmatch(r"[0-9]{16}", seller_id):
            raise ValueError("invalid Alipay app or seller ID")
        private = serialization.load_pem_private_key(private_key_pem, password=None)
        public = serialization.load_pem_public_key(alipay_public_key_pem)
        if not isinstance(private, rsa.RSAPrivateKey) or private.key_size < 2048:
            raise ValueError("Alipay RSA2 requires an RSA application key of at least 2048 bits")
        if not isinstance(public, rsa.RSAPublicKey) or public.key_size < 2048:
            raise ValueError("Alipay RSA2 requires an RSA platform key of at least 2048 bits")
        if public.public_numbers() == private.public_key().public_numbers():
            raise ValueError("Alipay public key must be distinct from the application public key")
        self.app_id = app_id
        self.seller_id = seller_id
        self._environment = environment
        self._private = private
        self._public = public

    @property
    def gateway(self) -> str:
        return _GATEWAYS[self._environment]

    def _params(
        self,
        method: str,
        business: dict[str, str],
        *,
        notify_url: str | None = None,
    ) -> dict[str, str]:
        fields = {
            "app_id": self.app_id,
            "method": method,
            "format": "JSON",
            "charset": "utf-8",
            "sign_type": "RSA2",
            "timestamp": datetime.now(_BEIJING).strftime(_TIME_FORMAT),
            "version": "1.0",
            "biz_content": json.dumps(business, ensure_ascii=False, separators=(",", ":")),
        }
        if notify_url is not None:
            fields["notify_url"] = notify_url
        signature = self._private.sign(_canonical(fields), padding.PKCS1v15(), hashes.SHA256())
        return {**fields, "sign": base64.b64encode(signature).decode("ascii")}

    def checkout_url(
        self,
        order_id: UUID,
        amount_minor: int,
        *,
        notify_url: str,
        subject: str,
    ) -> str:
        endpoint = urlsplit(notify_url)
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or "?" in notify_url
            or "#" in notify_url
            or endpoint.port == 0
            or len(notify_url) > 256
            or re.search(r"[\s\x00-\x1f\x7f\\]", notify_url)
        ):
            raise ValueError("invalid Alipay HTTPS notification URL")
        if not subject.strip() or len(subject) > 256 or re.search(r"[/=&\x00-\x1f\x7f]", subject):
            raise ValueError("invalid Alipay payment subject")
        fields = self._params(
            "alipay.trade.page.pay",
            {
                "out_trade_no": _wire_id(order_id),
                "total_amount": _yuan(amount_minor),
                "product_code": "FAST_INSTANT_TRADE_PAY",
                "subject": subject,
            },
            notify_url=notify_url,
        )
        return f"{self.gateway}?{urlencode(fields)}"

    def query_params(self, order_id: UUID) -> dict[str, str]:
        return self._params("alipay.trade.query", {"out_trade_no": _wire_id(order_id)})

    def refund_params(self, order_id: UUID, refund_id: UUID, amount_minor: int) -> dict[str, str]:
        return self._params(
            "alipay.trade.refund",
            {
                "out_trade_no": _wire_id(order_id),
                "out_request_no": _wire_id(refund_id),
                "refund_amount": _yuan(amount_minor),
            },
        )

    def refund_query_params(self, order_id: UUID, refund_id: UUID) -> dict[str, str]:
        return self._params(
            "alipay.trade.fastpay.refund.query",
            {
                "out_trade_no": _wire_id(order_id),
                "out_request_no": _wire_id(refund_id),
            },
        )

    def verified_response(self, raw: bytes, method: str) -> dict:
        if not 0 < len(raw) <= 131072:
            raise ValueError("invalid Alipay response size")
        message = raw.decode("utf-8").strip()
        decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
        fields = decoder.decode(message)
        node = method.replace(".", "_") + "_response"
        if not isinstance(fields, dict) or not isinstance(fields.get(node), dict):
            raise ValueError("missing Alipay response")
        signature = base64.b64decode(fields["sign"], validate=True)
        # Alipay signs the exact JSON value, including whitespace and escape sequences.
        key_start = re.compile(r"\{\s*").match(message).end()
        value_separator = re.compile(r"\s*:\s*")
        next_member = re.compile(r"\s*,\s*")
        for name in fields:
            _, key_end = decoder.raw_decode(message, key_start)
            start = value_separator.match(message, key_end).end()
            _, end = decoder.raw_decode(message, start)
            if name == node:
                self._public.verify(signature, message[start:end].encode(), padding.PKCS1v15(),
                                    hashes.SHA256())
                return fields[node]
            key_start = next_member.match(message, end).end()
        raise ValueError("missing signed Alipay response")

    def verify_payment(
        self,
        body: bytes,
        *,
        expected_order_id: UUID,
        expected_amount_minor: int,
    ) -> ProviderEvent:
        fields = _form(body)
        if fields.pop("sign_type", None) != "RSA2":
            raise ValueError("Alipay RSA2 signature required")
        try:
            signature = base64.b64decode(fields.pop("sign", ""), validate=True)
            self._public.verify(signature, _canonical(fields), padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError):
            raise ValueError("invalid Alipay notification signature") from None

        if (
            fields.get("notify_type") != "trade_status_sync"
            or fields.get("trade_status") not in {"TRADE_SUCCESS", "TRADE_FINISHED"}
            or any(fields.get(k) for k in ("gmt_refund", "refund_fee", "out_biz_no"))
        ):
            raise ValueError("expected a successful Alipay payment notification")
        if (
            fields.get("app_id") != self.app_id
            or fields.get("seller_id") != self.seller_id
            or fields.get("auth_app_id", self.app_id) != self.app_id
            or fields.get("out_trade_no") != _wire_id(expected_order_id)
        ):
            raise ValueError("Alipay payment identity mismatch")
        if (
            fields.get("charset", "utf-8").lower() != "utf-8"
            or fields.get("version", "1.0") != "1.0"
            or any(fields.get(k, "CNY") != "CNY" for k in ("currency", "trans_currency"))
        ):
            raise ValueError("unexpected Alipay notification format or currency")
        total = fields.get("total_amount", "")
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?", total):
            raise ValueError("invalid Alipay total_amount")
        whole, _, fraction = total.partition(".")
        if f"{whole}.{fraction.ljust(2, '0')}" != _yuan(expected_amount_minor):
            raise ValueError("Alipay payment amount mismatch")
        trade_no = fields.get("trade_no", "")
        if not re.fullmatch(r"[0-9]{1,64}", trade_no):
            raise ValueError("invalid Alipay trade_no")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", fields.get("notify_id", "")):
            raise ValueError("invalid Alipay notify_id")
        notification_time = _parse_time(fields.get("notify_time", ""))
        paid_at = (
            _parse_time(fields["gmt_payment"]) if "gmt_payment" in fields else notification_time
        )
        return ProviderEvent(
            event_id=f"alipay:{self._environment}:pay:{trade_no}",
            kind="payment.succeeded",
            merchant_id=self.seller_id,
            order_id=expected_order_id,
            amount_minor=expected_amount_minor,
            currency="CNY",
            provider_reference=trade_no,
            occurred_at=paid_at,
        )
