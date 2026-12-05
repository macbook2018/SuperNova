import json
import secrets
import socket
from datetime import UTC, datetime, timedelta

import pytest
from app.billing.merchant_preflight import main
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


@pytest.fixture
def merchant_files(tmp_path, monkeypatch):
    def block_network(*args, **kwargs):
        pytest.fail("merchant preflight attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", block_network)
    monkeypatch.setattr(socket.socket, "connect", block_network)
    monkeypatch.setattr(socket.socket, "connect_ex", block_network)

    merchant = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    platform = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Preflight test merchant")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(merchant.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(merchant, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    private = merchant.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    files = {
        "ALIPAY_PRIVATE_KEY_FILE": private,
        "ALIPAY_APP_PUBLIC_KEY_FILE": merchant.public_key().public_bytes(pem, spki),
        "ALIPAY_PUBLIC_KEY_FILE": platform.public_key().public_bytes(pem, spki),
        "WECHAT_MERCHANT_PRIVATE_KEY_FILE": private,
        "WECHAT_MERCHANT_CERT_FILE": cert.public_bytes(pem),
        "WECHAT_PAY_PUBLIC_KEY_FILE": platform.public_key().public_bytes(pem, spki),
        "WECHAT_API_V3_KEY_FILE": secrets.token_hex(16).encode("ascii") + b"\n",
    }
    paths = {}
    for variable, data in files.items():
        paths[variable] = tmp_path / variable.lower()
        paths[variable].write_bytes(data)
        monkeypatch.setenv(f"SUPERNOVA_{variable}", str(paths[variable]))
    for variable, value in {
        "ALIPAY_APP_ID": "2026000000000000",
        "ALIPAY_SELLER_ID": "2088000000000000",
        "ALIPAY_ENVIRONMENT": "sandbox",
        "WECHAT_APP_ID": "wx0123456789abcdef",
        "WECHAT_MCH_ID": "1900000000",
        "WECHAT_PAY_PUBLIC_KEY_ID": "PUB_KEY_ID_01234567890123456789012345678901",
    }.items():
        monkeypatch.setenv(f"SUPERNOVA_{variable}", value)
    return paths


def assert_result(channel, capsys, *, reason=None):
    assert main([channel]) == (0 if reason is None else 1)
    captured = capsys.readouterr()
    expected = {"channel": channel, "local_check": "passed" if reason is None else "failed"}
    if reason is not None:
        expected["reason"] = reason
    assert captured.err == ""
    assert json.loads(captured.out) == expected


@pytest.mark.parametrize("channel", ["alipay", "wechat-direct"])
def test_valid_merchant_files_pass_offline(channel, merchant_files, capsys):
    assert_result(channel, capsys)


@pytest.mark.parametrize(
    ("channel", "private_file"),
    [
        ("alipay", "ALIPAY_PRIVATE_KEY_FILE"),
        ("wechat-direct", "WECHAT_MERCHANT_PRIVATE_KEY_FILE"),
    ],
)
def test_mismatched_merchant_key(channel, private_file, merchant_files, capsys):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    merchant_files[private_file].write_bytes(
        other.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    assert_result(channel, capsys, reason="merchant key pair mismatch")


@pytest.mark.parametrize(
    ("channel", "variable"),
    [("alipay", "ALIPAY_SELLER_ID"), ("wechat-direct", "WECHAT_MCH_ID")],
)
def test_missing_configuration_names_only_the_variable(
    channel, variable, merchant_files, monkeypatch, capsys
):
    monkeypatch.delenv(f"SUPERNOVA_{variable}")
    assert_result(channel, capsys, reason=f"missing SUPERNOVA_{variable}")


def test_malformed_key_contents_are_redacted(merchant_files, capsys):
    merchant_files["ALIPAY_APP_PUBLIC_KEY_FILE"].write_bytes(b"private-parser-error-canary")
    assert_result(
        "alipay", capsys, reason="invalid identifier, key, certificate, or key file format"
    )


def test_unreadable_key_path_is_redacted(merchant_files, tmp_path, monkeypatch, capsys):
    variable = "SUPERNOVA_WECHAT_API_V3_KEY_FILE"
    monkeypatch.setenv(variable, str(tmp_path / "private-path-canary"))
    assert_result("wechat-direct", capsys, reason=f"unable to read {variable}")
