"""Check mounted merchant credentials locally, without sending or recording a payment."""

import argparse
import base64
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.billing.alipay_wire import AlipayPagePay
from app.billing.wechat_wire import WeChatNative


class ConfigError(ValueError):
    """A configuration error that may be safely shown to an operator."""


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(f"SUPERNOVA_{name}", "").strip()
    if not value:
        raise ConfigError(f"missing SUPERNOVA_{name}")
    return value


def _file(env: Mapping[str, str], name: str) -> bytes:
    path = Path(_required(env, name))
    try:
        with path.open("rb") as stream:
            data = stream.read(65537)
    except (OSError, ValueError):
        raise ConfigError(f"unable to read SUPERNOVA_{name}") from None
    if not data or len(data) > 65536:
        raise ConfigError(f"unexpected size for SUPERNOVA_{name}")
    return data


def _key_pair(private: bytes, public_key) -> None:
    key = serialization.load_pem_private_key(private, password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or not isinstance(public_key, rsa.RSAPublicKey):
        raise ConfigError("expected an RSA key pair")
    if key.public_key().public_numbers() != public_key.public_numbers():
        raise ConfigError("merchant key pair mismatch")


def _alipay_pem(env, name, *, private=False):
    data = _file(env, name).removeprefix(b"\xef\xbb\xbf").strip()
    if data.startswith(b"-----BEGIN "):
        return data
    # The Alipay merchant console also exports unarmored base64 DER.
    der = base64.b64decode(b"".join(data.split()), validate=True)
    if private:
        key = serialization.load_der_private_key(der, password=None)
        return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
    key = serialization.load_der_public_key(der)
    return key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def alipay_check(env: Mapping[str, str]) -> AlipayPagePay:
    private = _alipay_pem(env, "ALIPAY_PRIVATE_KEY_FILE", private=True)
    registered = serialization.load_pem_public_key(_alipay_pem(env, "ALIPAY_APP_PUBLIC_KEY_FILE"))
    _key_pair(private, registered)
    # The platform key verifies Alipay responses. It is distinct from the app's key.
    platform = _alipay_pem(env, "ALIPAY_PUBLIC_KEY_FILE")
    verifier = serialization.load_pem_public_key(platform)
    if not isinstance(verifier, rsa.RSAPublicKey) or (
        verifier.public_numbers() == registered.public_numbers()
    ):
        raise ConfigError("expected the Alipay platform verification key")
    return AlipayPagePay(
        _required(env, "ALIPAY_APP_ID"),
        _required(env, "ALIPAY_SELLER_ID"),
        private,
        platform,
        environment=_required(env, "ALIPAY_ENVIRONMENT"),
    )


def wechat_check(env: Mapping[str, str]) -> WeChatNative:
    cert = x509.load_pem_x509_certificate(_file(env, "WECHAT_MERCHANT_CERT_FILE"))
    now = datetime.now(UTC)
    if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
        raise ConfigError("merchant API certificate outside its validity period")
    private = _file(env, "WECHAT_MERCHANT_PRIVATE_KEY_FILE")
    _key_pair(private, cert.public_key())
    secret = _file(env, "WECHAT_API_V3_KEY_FILE").removesuffix(b"\n").removesuffix(b"\r")
    return WeChatNative(
        _required(env, "WECHAT_MCH_ID"),
        _required(env, "WECHAT_APP_ID"),
        format(cert.serial_number, "X"),
        private,
        _required(env, "WECHAT_PAY_PUBLIC_KEY_ID"),
        _file(env, "WECHAT_PAY_PUBLIC_KEY_FILE"),
        secret,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", choices=("alipay", "wechat-direct"))
    args = parser.parse_args(argv)
    try:
        check = alipay_check if args.channel == "alipay" else wechat_check
        check(os.environ)
    except ConfigError as exc:
        error = str(exc)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        # Parsers and libraries may include configuration values in their errors.
        error = "invalid identifier, key, certificate, or key file format"
    else:
        print(json.dumps({"channel": args.channel, "local_check": "passed"}))
        return 0
    print(json.dumps({"channel": args.channel, "local_check": "failed", "reason": error}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
