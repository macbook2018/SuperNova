"""All cryptographic material is ephemeral and the signed requests stay in memory."""

import base64
import json
import re
import secrets
import time
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.billing.wechat_wire import WeChatNative
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MERCHANT = "1900000109"
APP_ID = "wx0123456789abcdef"
SERIAL = "ABCDEF567890"
PLATFORM_ID = "PUB_KEY_ID_3000000001"
URL = "https://example.invalid/merchant/notify"
ORDER = uuid4()
REFUND = uuid4()
TRANSFER = "4200000000123456789"
REFUND_REF = "5030000000123456789"
SUCCESS_TIME = "2026-11-30T23:30:00+08:00"


@pytest.fixture(scope="module")
def materials():
    merchant = rsa.generate_private_key(65537, 2048)
    platform = rsa.generate_private_key(65537, 2048)
    key = AESGCM.generate_key(bit_length=256)
    private_pem = merchant.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = platform.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    wire = WeChatNative(MERCHANT, APP_ID, SERIAL, private_pem, PLATFORM_ID, public_pem, key)
    return wire, merchant, platform, key


def test_sign_wire_bytes_including_query_and_chinese_description(materials):
    wire, merchant, _, _ = materials
    purchase = wire.prepare_purchase(ORDER, 100, "套餐续费", URL)
    refund = wire.prepare_refund(ORDER, REFUND, 100, 40, URL)
    query = wire.prepare_payment_query(ORDER)
    refund_query = wire.prepare_refund_query(REFUND)

    assert purchase.method == refund.method == "POST"
    assert purchase.path == "/v3/pay/transactions/native"
    assert json.loads(purchase.body) == {
        "mchid": MERCHANT,
        "appid": APP_ID,
        "out_trade_no": ORDER.hex,
        "description": "套餐续费",
        "notify_url": URL,
        "amount": {"total": 100, "currency": "CNY"},
    }
    assert refund.path == "/v3/refund/domestic/refunds"
    assert json.loads(refund.body) == {
        "out_trade_no": ORDER.hex,
        "out_refund_no": REFUND.hex,
        "notify_url": URL,
        "amount": {"total": 100, "refund": 40, "currency": "CNY"},
    }
    assert refund_query.method == query.method == "GET"
    assert query.path == f"/v3/pay/transactions/out-trade-no/{ORDER.hex}?mchid={MERCHANT}"
    assert refund_query.path == f"/v3/refund/domestic/refunds/{REFUND.hex}"
    assert query.body == refund_query.body == b""

    nonces = set()
    for req in (purchase, refund, query, refund_query):
        assert req.headers["Wechatpay-Serial"] == PLATFORM_ID
        algorithm, auth = req.headers["Authorization"].split(" ", 1)
        assert algorithm == "WECHATPAY2-SHA256-RSA2048"
        parts = dict(re.findall(r'(\w+)="([^"]+)"', auth))
        assert parts["mchid"] == MERCHANT and parts["serial_no"] == SERIAL
        canonical = "\n".join((req.method, req.path, parts["timestamp"], parts["nonce_str"], ""))
        merchant.public_key().verify(
            base64.b64decode(parts["signature"]),
            canonical.encode() + req.body + b"\n",
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        nonces.add(parts["nonce_str"])
    assert len(nonces) == 4


def test_prepare_validates_input(materials):
    wire = materials[0]
    for amount in (True, 0, -1, 1.2, 2**63):
        with pytest.raises(ValueError):
            wire.prepare_purchase(ORDER, amount, "Credit", URL)
    for url in (
        "http://merchant.test/hook",
        "https://merchant.test",
        URL + "?x=y",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://example.invalid:invalid/hook",
    ):
        with pytest.raises(ValueError):
            wire.prepare_purchase(ORDER, 1, "Credit", url)
    with pytest.raises(ValueError):
        wire.prepare_refund(ORDER, REFUND, 20, 3, URL, currency="USD")
    with pytest.raises(ValueError):
        wire.prepare_refund(ORDER, REFUND, 20, 21, URL)


def test_merchant_key_cannot_be_configured_as_the_wechat_platform(materials):
    _, merchant, _, key = materials
    private_pem = merchant.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_pem = merchant.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    with pytest.raises(ValueError, match="distinct"):
        WeChatNative(MERCHANT, APP_ID, SERIAL, private_pem, PLATFORM_ID, public_pem, key)


def payment():
    return {
        "mchid": MERCHANT,
        "appid": APP_ID,
        "out_trade_no": ORDER.hex,
        "trade_type": "NATIVE",
        "trade_state": "SUCCESS",
        "transaction_id": TRANSFER,
        "success_time": SUCCESS_TIME,
        "amount": {"total": 100, "payer_total": 98, "currency": "CNY", "payer_currency": "CNY"},
    }


def refund():
    return {
        "mchid": MERCHANT,
        "out_trade_no": ORDER.hex,
        "out_refund_no": REFUND.hex,
        "transaction_id": TRANSFER,
        "refund_id": REFUND_REF,
        "refund_status": "SUCCESS",
        "success_time": SUCCESS_TIME,
        "amount": {"total": 100, "refund": 40, "payer_total": 98, "payer_refund": 39},
    }


def envelope(key, event, data, *, aad=b"transaction"):
    nonce = secrets.token_hex(6)
    cipher = AESGCM(key).encrypt(nonce.encode(), json.dumps(data).encode(), aad)
    resource = {
        "original_type": "transaction" if event.startswith("TRANSACTION.") else "refund",
        "algorithm": "AEAD_AES_256_GCM",
        "nonce": nonce,
        "ciphertext": base64.b64encode(cipher).decode(),
    }
    if aad:
        resource["associated_data"] = aad.decode()
    return {
        "id": str(uuid4()),
        "create_time": "2026-12-01T10:00:01Z",
        "resource_type": "encrypt-resource",
        "event_type": event,
        "resource": resource,
    }


def signed(platform, notice, *, timestamp=None):
    body = json.dumps(notice, indent=2).encode() + b"\n"
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    nonce = secrets.token_hex(16)
    signature = platform.sign(
        timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body + b"\n",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return body, {
        "wechatpay-timestamp": timestamp,
        "WECHATPAY-NONCE": nonce,
        "Wechatpay-Serial": PLATFORM_ID,
        "Wechatpay-Signature": base64.b64encode(signature).decode(),
    }


def test_payment_verifies_raw_body_and_binds_channel_event(materials):
    wire, merchant, platform, key = materials
    notice = envelope(key, "TRANSACTION.SUCCESS", payment())
    body, headers = signed(platform, notice)
    expected = {"order_id": ORDER, "amount_minor": 100, "transaction_id": TRANSFER}
    result = wire.verify_payment(body, headers, **expected)
    assert result.kind == "payment.succeeded" and result.refund_id is None
    assert result.event_id == notice["id"] and result.order_id == ORDER
    assert (
        result.amount_minor == 100 and result.currency == "CNY" and result.merchant_id == MERCHANT
    )
    assert result.occurred_at == datetime(2026, 11, 30, 15, 30, tzinfo=UTC)
    assert result.provider_reference == TRANSFER
    assert wire.verify_payment(body, headers, **expected) == result

    for changed, hdr in (
        (body.strip(), headers),
        (body, {**headers, "Wechatpay-Serial": "PUB_KEY_ID_999"}),
        (body, {**headers, "Wechatpay-Signature-Type": "unknown"}),
        (body, {**headers, "Wechatpay-Signature": "WECHATPAY/SIGNTEST/test"}),
        (body, {**headers, "Wechatpay-Nonce": "duplicate"}),
        signed(merchant, notice),  # Merchant signs requests; only the platform signs notifications.
        signed(platform, notice, timestamp=int(time.time()) - 305),
        signed(platform, notice, timestamp=int(time.time()) + 305),
    ):
        with pytest.raises(ValueError):
            wire.verify_payment(changed, hdr, **expected)
    with pytest.raises(ValueError):
        wire.verify_payment(body, headers, **{**expected, "transaction_id": "different"})
    oversized = notice | {"summary": "x" * 16_384}
    with pytest.raises(ValueError, match="size"):
        wire.verify_payment(*signed(platform, oversized), **expected)
    notice["resource"]["associated_data"] += "-changed"
    with pytest.raises(ValueError, match="encrypted"):
        wire.verify_payment(*signed(platform, notice), **expected)


@pytest.mark.parametrize(
    "fields",
    [
        {"mchid": "1900000100"},
        {"appid": "wx0123456789abcdee"},
        {"out_trade_no": uuid4().hex},
        {"trade_type": "JSAPI"},
        {"trade_state": "NOTPAY"},
        {"transaction_id": ""},
        {"amount": {"total": 100, "currency": "JPY"}},
        {"amount": {"total": 99, "currency": "CNY"}},
        {"amount": {"total": 100.0, "currency": "CNY"}},
        {"success_time": "2026-11-30T10:30:00"},
    ],
)
def test_authenticated_payment_rejects_inconsistent_state_or_instructions(materials, fields):
    wire, _, platform, key = materials
    notice = envelope(key, "TRANSACTION.SUCCESS", payment() | fields)
    with pytest.raises(ValueError):
        wire.verify_payment(*signed(platform, notice), order_id=ORDER, amount_minor=100)


def test_refund_without_app_or_currency_binds_original_payment_and_counts_order_fen(materials):
    wire, _, platform, key = materials
    expected = {
        "order_id": ORDER,
        "refund_id": REFUND,
        "total_minor": 100,
        "amount_minor": 40,
        "transaction_id": TRANSFER,
        "provider_refund_id": REFUND_REF,
    }
    notice = envelope(key, "REFUND.SUCCESS", refund(), aad=b"")
    event = wire.verify_refund(*signed(platform, notice), **expected)
    assert event.event_id == notice["id"] and event.refund_id == REFUND and event.order_id == ORDER
    assert event.provider_reference == REFUND_REF and event.kind == "refund.succeeded"
    assert event.amount_minor == 40 and event.merchant_id == MERCHANT and event.currency == "CNY"
    assert event.occurred_at == datetime(2026, 11, 30, 15, 30, tzinfo=UTC)

    closed = refund() | {"refund_status": "CLOSED"}
    del closed["success_time"]
    notice = envelope(key, "REFUND.CLOSED", closed)
    event = wire.verify_refund(*signed(platform, notice), **expected)
    assert event.kind == "refund.failed" and event.occurred_at == datetime(
        2026, 12, 1, 10, 0, 1, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        wire.verify_refund(*signed(platform, notice), **expected, currency="USD")


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("REFUND.CLOSED", {}),
        ("REFUND.ABNORMAL", {"refund_status": "ABNORMAL"}),
        ("REFUND.SUCCESS", {"transaction_id": "wrong"}),
        ("REFUND.SUCCESS", {"refund_id": "wrong"}),
        ("REFUND.SUCCESS", {"mchid": "0000000000"}),
        ("REFUND.SUCCESS", {"out_trade_no": uuid4().hex}),
        ("REFUND.SUCCESS", {"out_refund_no": uuid4().hex}),
        ("REFUND.SUCCESS", {"amount": {"total": 99, "refund": 40}}),
        ("REFUND.SUCCESS", {"amount": {"total": 100, "refund": 41}}),
        ("REFUND.SUCCESS", {"amount": {"total": 100, "refund": 40, "currency": "EUR"}}),
    ],
)
def test_verified_refund_requires_matching_instruction_and_terminal_state(materials, event, fields):
    wire, _, platform, key = materials
    notice = envelope(key, event, refund() | fields, aad=b"refund")
    with pytest.raises(ValueError):
        wire.verify_refund(
            *signed(platform, notice),
            order_id=ORDER,
            refund_id=REFUND,
            total_minor=100,
            amount_minor=40,
            transaction_id=TRANSFER,
            provider_refund_id=REFUND_REF,
        )
