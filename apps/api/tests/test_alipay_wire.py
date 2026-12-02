import base64
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from app.billing.alipay_wire import AlipayPagePay
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

ORDER = UUID("26bcc03a-f483-4901-9e4a-44d5b43ff338")
APP = "2026000000000000"
SELLER = "2088000000000000"
CALLBACK = "https://example.test/webhooks/alipay"
TRADE = "2026102122001400000000000001"


@pytest.fixture(scope="module")
def keys():
    return (
        rsa.generate_private_key(public_exponent=65537, key_size=2048),
        rsa.generate_private_key(public_exponent=65537, key_size=2048),
    )


def private_pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def public_pem(key):
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


@pytest.fixture(scope="module")
def wire(keys):
    merchant, alipay = keys
    return AlipayPagePay(APP, SELLER, private_pem(merchant), public_pem(alipay))


def check_request(params, merchant):
    fields = params.copy()
    signature = base64.b64decode(fields.pop("sign"), validate=True)
    message = "&".join(f"{key}={value}" for key, value in sorted(fields.items())).encode("utf-8")
    merchant.public_key().verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
    assert fields["app_id"] == APP
    assert fields["sign_type"] == "RSA2"
    assert fields["version"] == "1.0"
    assert fields["charset"] == "utf-8"
    return json.loads(fields["biz_content"])


def notice(**changes):
    return {
        "app_id": APP,
        "auth_app_id": APP,
        "seller_id": SELLER,
        "out_trade_no": ORDER.hex,
        "notify_id": "fixture010101",
        "notify_type": "trade_status_sync",
        "notify_time": "2026-12-01 21:59:05",
        "gmt_payment": "2026-12-01 20:15:12",
        "total_amount": "1.20",
        "trade_no": TRADE,
        "trade_status": "TRADE_SUCCESS",
        "sign_type": "RSA2",
        "charset": "UTF-8",
        "version": "1.0",
        "subject": "支持 A & B",
        **changes,
    }


def signed_body(fields, key):
    # Build the external notification without the adapter's request signing code.
    signed = sorted((k, v) for k, v in fields.items() if k not in {"sign_type", "sign"})
    message = "&".join(k + "=" + v for k, v in signed).encode("utf-8")
    signature = key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    return urlencode({**fields, "sign": base64.b64encode(signature)}).encode("ascii")


def verify(wire, body, amount=120):
    return wire.verify_payment(body, expected_order_id=ORDER, expected_amount_minor=amount)


def test_checkout_request_uses_signed_utf8_and_beijing_time(wire, keys):
    now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    subject = "套餐 A 与 B"
    url = urlsplit(wire.checkout_url(ORDER, 120, notify_url=CALLBACK, subject=subject))
    assert url.scheme == "https"
    assert url.netloc == "openapi-sandbox.dl.alipaydev.com"
    assert url.path == "/gateway.do"
    params = dict(parse_qsl(url.query, strict_parsing=True))
    assert params["notify_url"] == CALLBACK
    assert params["method"] == "alipay.trade.page.pay"
    assert abs(datetime.strptime(params["timestamp"], "%Y-%m-%d %H:%M:%S") - now) < timedelta(
        seconds=5
    )
    assert check_request(params, keys[0]) == {
        "subject": subject,
        "total_amount": "1.20",
        "product_code": "FAST_INSTANT_TRADE_PAY",
        "out_trade_no": ORDER.hex,
    }


def test_fixed_environment_gateways(keys):
    merchant, alipay = keys
    args = (APP, SELLER, private_pem(merchant), public_pem(alipay))
    prod = AlipayPagePay(*args, environment="production")
    assert prod.gateway == "https://openapi.alipay.com/gateway.do"
    assert prod.checkout_url(ORDER, 1, notify_url=CALLBACK, subject="fixture").startswith(
        prod.gateway + "?"
    )
    with pytest.raises(ValueError, match="environment"):
        AlipayPagePay(*args, environment="https://example.test")


def test_rejects_swapped_or_non_rsa_keys(keys):
    merchant, platform = keys
    elliptic = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(ValueError, match="distinct"):
        AlipayPagePay(APP, SELLER, private_pem(merchant), public_pem(merchant))
    with pytest.raises(ValueError, match="application key"):
        AlipayPagePay(APP, SELLER, private_pem(elliptic), public_pem(platform))
    with pytest.raises(ValueError, match="platform key"):
        AlipayPagePay(APP, SELLER, private_pem(merchant), public_pem(elliptic))


@pytest.mark.parametrize("amount", [0, -1, True, 1.0, "100", 10_000_000_001])
def test_rejects_invalid_request_amount(wire, amount):
    with pytest.raises(ValueError):
        wire.checkout_url(ORDER, amount, notify_url=CALLBACK, subject="fixture")
    with pytest.raises(ValueError):
        wire.refund_params(ORDER, uuid4(), amount)


@pytest.mark.parametrize(
    "callback",
    [
        "http://example.test/n",
        "/relative",
        "https:///n",
        "https://user@example.test/n",
        CALLBACK + "?x=2",
        CALLBACK + "#f",
        "https://example.test:70000/n",
        "https://example.test/\nn",
        "https://example.test\\path/n",
    ],
)
def test_rejects_invalid_callback(wire, callback):
    with pytest.raises(ValueError):
        wire.checkout_url(ORDER, 1, notify_url=callback, subject="fixture")


@pytest.mark.parametrize("subject", [" ", "x" * 257, "x\n", "A/B", "A=B", "A&B"])
def test_rejects_invalid_subject(wire, subject):
    with pytest.raises(ValueError):
        wire.checkout_url(ORDER, 1, notify_url=CALLBACK, subject=subject)


def test_query_and_refund_requests_sign_stable_business_identifiers(wire, keys):
    refund = uuid4()
    order_fields = {"out_trade_no": ORDER.hex}
    refund_fields = {**order_fields, "out_request_no": refund.hex}
    for method, params, expected in [
        ("alipay.trade.query", wire.query_params(ORDER), order_fields),
        (
            "alipay.trade.refund",
            wire.refund_params(ORDER, refund, 1),
            {**refund_fields, "refund_amount": "0.01"},
        ),
        (
            "alipay.trade.fastpay.refund.query",
            wire.refund_query_params(ORDER, refund),
            refund_fields,
        ),
    ]:
        assert params["method"] == method
        assert check_request(params, keys[0]) == expected


def test_verified_event_stable_across_redelivery_and_completed_trade(wire, keys):
    event = verify(wire, signed_body(notice(), keys[1]))
    assert event.provider_reference == TRADE
    assert event.order_id == ORDER
    assert event.merchant_id == SELLER
    assert event.amount_minor == 120 and event.currency == "CNY"
    assert event.kind == "payment.succeeded" and event.refund_id is None
    assert event.occurred_at == datetime(2026, 12, 1, 12, 15, 12, tzinfo=UTC)
    completed = notice(
        trade_status="TRADE_FINISHED",
        notify_id="fixture2",
        notify_time="2026-12-02 14:05:00",
        total_amount="1.2",
    )
    assert verify(wire, signed_body(completed, keys[1])) == event


@pytest.mark.parametrize(
    "change",
    [
        {"app_id": "other"},
        {"auth_app_id": "other"},
        {"seller_id": "2088000000000001"},
        {"out_trade_no": uuid4().hex},
        {"trade_status": "WAIT_BUYER_PAY"},
        {"trade_status": "TRADE_CLOSED"},
        {"trade_no": ""},
        {"notify_type": "trade_status_query"},
        {"notify_id": ""},
        {"total_amount": "1.21"},
        {"total_amount": "1.200"},
        {"total_amount": "1.2e0"},
        {"total_amount": "-1.20"},
        {"total_amount": "NaN"},
        {"total_amount": "１.２０"},
        {"charset": "gbk"},
        {"version": "2.0"},
        {"currency": "USD"},
        {"trans_currency": "USD"},
        {"gmt_payment": "2026-13-01 09:00:00"},
        {"notify_time": "2026-12-01T20:15:12Z"},
        {"sign_type": "RSA"},
        {"out_biz_no": "refund"},
        {"gmt_refund": "2026-12-01 20:16:00"},
        {"refund_fee": "0.50"},
    ],
)
def test_signed_notification_must_match_payment_and_order(wire, keys, change):
    with pytest.raises(ValueError):
        verify(wire, signed_body(notice(**change), keys[1]))


def test_terminals_and_decimal_limits(wire, keys):
    for minor, total in ((100, "1"), (1, "0.01"), (10_000_000_000, "100000000.00")):
        body = signed_body(notice(total_amount=total), keys[1])
        assert verify(wire, body, minor).amount_minor == minor


def test_notification_covers_all_decoded_fields_and_requires_platform_signature(wire, keys):
    fields = notice(optional_new_field="future")
    body = signed_body(fields, keys[1])
    assert verify(wire, body).order_id == ORDER
    for invalid in [
        body.replace(b"future", b"changed"),
        body + b"&new=value",
        signed_body(fields, keys[0]),
        body.replace(b"sign=", b"sig="),
    ]:
        with pytest.raises(ValueError, match="signature"):
            verify(wire, invalid)


@pytest.mark.parametrize(
    "suffix",
    [
        b"&app_id=a",
        b"&%61pp_id=a",
        b"&=v",
        b"&key",
        b"&key=%GG",
        b"&key=%ff",
        b"&key=%",
        b"&key=one%26a%3Db",
        b"&key=%00",
        b"&",
        b"&big=" + b"x" * 16_384,
    ],
)
def test_rejects_malformed_notification(wire, keys, suffix):
    with pytest.raises(ValueError):
        verify(wire, signed_body(notice(), keys[1]) + suffix)
