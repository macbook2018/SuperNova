"""Fetch a direct merchant's official daily trade file over verified TLS."""

import csv
import hashlib
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx
from cryptography.exceptions import InvalidSignature

from app.billing.statement_csv import MAX_BYTES, StatementFormatError, alipay_rows, wechat_rows

WX = "api.mch.weixin.qq.com"
ALI = "dwbillcenter.alipay.com"


class StatementError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


@dataclass
class Statement:
    rows: dict
    sha256: str


def _download(url, headers=None):
    data = bytearray()
    with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
        with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                if len(chunk) + len(data) > MAX_BYTES:
                    raise StatementFormatError("账单过大")
                data.extend(chunk)
    return bytes(data)


def _url(value, host, *, allow_http_upgrade=False):
    if not isinstance(value, str) or len(value) > 4096:
        raise StatementFormatError("无效的账单下载地址")
    url = urlsplit(value)
    scheme_ok = url.scheme == "https" or (allow_http_upgrade and url.scheme == "http")
    if not scheme_ok or url.netloc.lower() != host or url.fragment or not url.query:
        raise StatementFormatError("账单下载地址不属于指定渠道")
    return url._replace(scheme="https")


def _unavailable(code):
    code = str(code).upper()
    if code in {
        "NO_STATEMENT_EXIST",
        "STATEMENT_CREATING",
        "ISP.BILL_NOT_EXIST",
        "ISP.BILL_NOT_READY",
        "BILL_NOT_EXIST",
    }:
        raise StatementError("not_ready", "渠道尚未生成该日交易账单（无交易日也可能不出账）")
    if code in {
        "NO_AUTH",
        "NOAUTH",
        "SIGN_ERROR",
        "PARAM_ERROR.MCHID",
        "ISV.INSUFFICIENT-USER-PERMISSIONS",
        "ISV.INSUFFICIENT-ISV-PERMISSIONS",
        "ISV.INSUFFICIENT-PERMISSIONS",
        "ACQ.ACCESS_FORBIDDEN",
        "40006",
    }:
        raise StatementError("permission_denied", "渠道拒绝商户授权，请核对交易账单下载权限")
    safe = code if re.fullmatch(r"[A-Z0-9_.-]{1,80}", code) else "UNKNOWN"
    raise StatementError("fetch_failed", f"渠道未提供交易账单（{safe}）")


def fetch_statement(provider, day: date):
    try:
        if provider.name == "wechat_native":
            path = "/v3/bill/tradebill?bill_date=" + day.isoformat() + "&bill_type=ALL"
            request = provider.wire._prepare("GET", path)
            with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
                response = client.get(f"https://{WX}{path}", headers=request.headers)
            if response.status_code in {401, 403}:
                _unavailable("NO_AUTH")
            if response.status_code >= 500:
                response.raise_for_status()
            try:
                result = provider.wire.verified_json(response.content, response.headers)
            except (TypeError, ValueError):
                raise StatementError(
                    "invalid_statement", "微信账单下载响应验签或格式校验失败"
                ) from None
            if response.status_code != 200 or "code" in result:
                _unavailable(result.get("code", response.status_code))
            url = _url(result["download_url"], WX)
            if url.path != "/v3/billdownload/file":
                raise StatementFormatError("微信账单下载路径无效")
            signed = provider.wire._prepare("GET", url.path + "?" + url.query)
            data = _download(urlunsplit(url), signed.headers)
            algo = {"SHA1": "sha1", "SHA256": "sha256"}.get(result.get("hash_type"))
            if not algo or hashlib.new(algo, data).hexdigest() != result["hash_value"].lower():
                raise StatementFormatError("微信账单文件摘要不符")
            rows = wechat_rows(data, day, provider.merchant_id)
        else:
            params = provider.wire._params(
                "alipay.data.dataservice.bill.downloadurl.query",
                {"bill_type": "trade", "bill_date": day.isoformat()},
            )
            result = provider.signed_call(params)
            if result.get("code") != "10000":
                _unavailable(result.get("sub_code") or result.get("code"))
            url = _url(result["bill_download_url"], ALI, allow_http_upgrade=True)
            scope = parse_qs(url.query)
            if "userId" in scope and scope["userId"] != [provider.merchant_id]:
                raise StatementFormatError("支付宝账单下载地址商户不符")
            data = _download(urlunsplit(url))
            rows = alipay_rows(data, day, provider.merchant_id)
        return Statement(rows, hashlib.sha256(data).hexdigest())
    except StatementFormatError as exc:
        raise StatementError("invalid_statement", str(exc)) from None
    except InvalidSignature:
        raise StatementError("invalid_statement", "支付宝账单下载响应验签失败") from None
    except httpx.TimeoutException:
        raise StatementError("fetch_failed", "渠道连接超时，请稍后重新获取") from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            _unavailable("NO_AUTH")
        raise StatementError(
            "fetch_failed", f"获取账单失败（HTTP {exc.response.status_code}）"
        ) from None
    except httpx.HTTPError:
        raise StatementError("fetch_failed", "渠道连接中断，请稍后重新获取") from None
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        csv.Error,
        zipfile.BadZipFile,
        NotImplementedError,
        RuntimeError,
    ):
        raise StatementError(
            "invalid_statement", "账单验签、文件完整性、商户或明细格式校验失败"
        ) from None
