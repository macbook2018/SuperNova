"""Decode merchant trade statements. Persist only reconciliation identifiers and amounts."""

import csv
import io
import re
import zipfile
from collections import defaultdict
from datetime import date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
MAX_BYTES = 32 * 1024 * 1024


class StatementFormatError(ValueError):
    """Only controlled format diagnostics are safe for the finance console."""


def reference(value):
    if not value or len(value) > 128:
        raise StatementFormatError("交易标识缺失或过长")
    if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}", value):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return value


def minor(value, *, refund=False):
    if not re.fullmatch(r"-?[0-9]{1,13}(?:\.[0-9]{1,2})?", value):
        raise StatementFormatError("金额不是有效的人民币分值")
    if value.startswith("-") and not refund:
        raise StatementFormatError("收款金额为负")
    whole, _, fraction = value.lstrip("-").partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0"))


def _rows(raw):
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        decoded = raw.decode("gb18030")
    for row in csv.reader(io.StringIO(decoded, newline=""), strict=True):
        fields = [item.strip().removeprefix(chr(96)).strip() for item in row]
        while fields and not fields[-1]:
            fields.pop()
        if fields:
            yield fields


def _append(
    grouped, day, time, kind, order, refund, channel_ref, amount, *, original=None, state=None
):
    stamp = datetime.strptime(time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING)
    if stamp.date() != day:
        raise StatementFormatError("明细交易日与请求账单日不符")
    order = reference(order)
    key = (kind, reference(refund) if kind == "refund" else order)
    if not channel_ref or len(channel_ref) > 128:
        raise StatementFormatError("渠道流水号缺失或过长")
    row = dict(
        event_id=channel_ref,
        order_id=order,
        provider_reference=channel_ref,
        amount_minor=minor(amount, refund=kind == "refund"),
        occurred_at=stamp.isoformat(),
        currency="CNY",
    )
    if original:
        row["original_provider_reference"] = original
    if state:
        row["channel_refund_state"] = state
    grouped[key].append(row)


def wechat_rows(raw: bytes, day: date, merchant: str):
    rows = iter(_rows(raw))
    header = next(rows, [])
    required = {
        "交易时间",
        "商户号",
        "交易状态",
        "商户订单号",
        "微信订单号",
        "订单金额",
        "微信退款单号",
        "商户退款单号",
        "申请退款金额",
        "退款状态",
        "货币种类",
    }
    if not required.issubset(header) or len(header) != len(set(header)):
        raise StatementFormatError("微信交易账单表头无效")
    grouped = defaultdict(list)
    count = 0
    for values in rows:
        if values[0] == "总交易单数":
            summary = next(rows, [])
            if not summary or int(summary[0]) != count or next(rows, None) is not None:
                raise StatementFormatError("微信账单汇总笔数不符")
            return grouped
        if len(values) > len(header):
            raise StatementFormatError("微信账单明细列数无效")
        row = dict(zip(header, values + [""] * (len(header) - len(values)), strict=True))
        if row["商户号"] != merchant or row["货币种类"] != "CNY":
            raise StatementFormatError("微信账单商户或币种不符")
        status = row["交易状态"]
        if status == "SUCCESS":
            _append(
                grouped,
                day,
                row["交易时间"],
                "payment",
                row["商户订单号"],
                "",
                row["微信订单号"],
                row["订单金额"],
            )
        elif status in {"REFUND", "REVOKED"}:
            _append(
                grouped,
                day,
                row["交易时间"],
                "refund",
                row["商户订单号"],
                row["商户退款单号"],
                row["微信退款单号"],
                row["申请退款金额"],
                original=row["微信订单号"],
                state=row["退款状态"] or "UNKNOWN",
            )
        else:
            raise StatementFormatError("微信交易账单含未支持的交易状态")
        count += 1
    raise StatementFormatError("微信交易账单缺少汇总行")


def alipay_rows(raw: bytes, day: date, merchant: str):
    grouped = defaultdict(list)
    details = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = [
            f
            for f in archive.infolist()
            if f.filename.lower().endswith(".csv") and not f.filename.startswith("__MACOSX/")
        ]
        if len(entries) > 64 or sum(f.file_size for f in entries) > MAX_BYTES:
            raise StatementFormatError("支付宝账单超出读取上限")
        for entry in entries:
            header = None
            for values in _rows(archive.read(entry)):
                first = values[0]
                if first.startswith("#"):
                    if first.startswith(("#账号", "#商户号")):
                        ids = re.findall(r"(?<!\d)2088\d{12}(?!\d)", first)
                        if ids and merchant not in ids:
                            raise StatementFormatError("支付宝账单商户不符")
                    continue
                if header is None:
                    if "支付宝交易号" not in values:
                        continue  # The business summary CSV contains no transaction columns.
                    header = [
                        v.replace("商家订单号", "商户订单号")
                        .replace("（元）", "")
                        .replace("(元)", "")
                        .replace("退款批次号/请求号", "退款批次号")
                        for v in values
                    ]
                    required = {
                        "支付宝交易号",
                        "商户订单号",
                        "业务类型",
                        "完成时间",
                        "订单金额",
                        "退款批次号",
                    }
                    if not required.issubset(header) or len(set(header)) != len(header):
                        raise StatementFormatError("支付宝业务明细表头无效")
                    details += 1
                    continue
                if len(values) > len(header):
                    raise StatementFormatError("支付宝账单明细列数无效")
                row = dict(zip(header, values + [""] * (len(header) - len(values)), strict=True))
                if row.get("币种", "CNY") not in {"CNY", "人民币"}:
                    raise StatementFormatError("支付宝交易账单币种不符")
                trade = row["支付宝交易号"]
                kind = row["业务类型"]
                if kind not in {"交易", "收款", "退款"}:
                    raise StatementFormatError("支付宝账单含未支持的业务类型")
                refund = row["退款批次号"] if kind == "退款" else ""
                _append(
                    grouped,
                    day,
                    row["完成时间"],
                    "refund" if kind == "退款" else "payment",
                    row["商户订单号"],
                    refund,
                    refund if kind == "退款" else trade,
                    row["订单金额"],
                    original=trade if kind == "退款" else None,
                )
    if not details:
        raise StatementFormatError("支付宝账单缺少交易明细文件")
    return grouped
