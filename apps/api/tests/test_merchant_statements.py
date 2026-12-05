"""Sanitized direct-merchant files with a signed URL response, ZIP/GBK and WeChat CSV."""

import csv
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from app.billing import alipay_checkout, finance, merchant_statements, payments
from app.billing.payment_provider import ProviderEvent, get_payment_provider
from app.billing.refund_workflow import review
from app.models.billing import BillingLedgerTransaction, TenantSubscription
from app.models.finance import PaymentDifference
from sqlalchemy import func, select
from test_alipay_checkout import merchant as alipay_fixture
from test_alipay_wire import keys
from test_merchant_queries import response
from test_payment_finance import workspace as test_db
from test_wechat_native_checkout import merchant as wechat_fixture
from test_wechat_wire import materials, signed

workspace = test_db
alipay_merchant = alipay_fixture
wechat_merchant = wechat_fixture
merchant_keys = keys
wire_keys = materials
PAID = datetime(2026, 1, 8, 15, 59, 58, tzinfo=UTC)
REFUND = datetime(2026, 1, 8, 16, 0, 2, tzinfo=UTC)


def bill(channel, merchant, rows, *, summary=None, detail=True, end_marker=True, footer=()):
    buf = io.StringIO(newline="")
    out = csv.writer(buf)
    if channel == "wechat_native":
        out.writerow(
            [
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
            ]
        )
        for stamp, oid, trade, amount, refund, refund_ref in rows:
            out.writerow(
                [
                    chr(96) + str(v)
                    for v in (
                        stamp,
                        merchant,
                        "REFUND" if refund else "SUCCESS",
                        oid,
                        trade,
                        "0.00" if refund else amount,
                        refund_ref or "0",
                        refund or "0",
                        amount if refund else "0.00",
                        "SUCCESS" if refund else "",
                        "CNY",
                    )
                ]
            )
        out.writerow(["总交易单数", "应结订单总金额"])
        out.writerow([chr(96) + str(len(rows)), chr(96) + "0.00"])
        return buf.getvalue().encode("utf-8-sig")
    out.writerow(["#支付宝业务明细查询"])
    out.writerow(["#账号:[" + merchant + "]"])
    out.writerow(
        ["支付宝交易号", "商户订单号", "业务类型", "完成时间", "订单金额（元）", "退款批次号"]
    )
    for stamp, oid, trade, amount, refund, _ in rows:
        out.writerow(
            [
                trade + "\t",
                oid + "\t",
                "退款" if refund else "交易",
                stamp,
                "-" + amount if refund else amount,
                refund or "",
            ]
        )
    if end_marker:
        out.writerow(["#业务明细列表结束"])
    for line in footer:
        out.writerow([line])
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        if summary is None:
            summary = f"交易笔数,交易总额\n{len(rows)},0.00\n"
        archive.writestr("汇总.csv", summary.encode("gb18030"))
        if detail:
            archive.writestr("业务明细.csv", buf.getvalue().encode("gb18030"))
    return stream.getvalue()


@pytest.mark.parametrize("channel", ["wechat_native", "alipay_page"])
def test_signed_merchant_statement_matches_ledger_and_preserves_every_run(
    workspace, alipay_merchant, wechat_merchant, monkeypatch, channel
):
    db, tenant, actor = workspace
    provider = get_payment_provider(channel)

    def new_order(key):
        return payments.create_order(
            db, tenant, kind="topup", idempotency_key=key, amount_minor=1234, channel=channel
        )

    order = new_order("settled")
    trade = "420000000012345" if channel == "wechat_native" else "20260000000999"
    event = ProviderEvent(
        event_id="fixture-pay",
        kind="payment.succeeded",
        merchant_id=provider.merchant_id,
        order_id=order.id,
        amount_minor=1234,
        currency="CNY",
        provider_reference=trade,
        occurred_at=PAID,
    )
    payments._apply_event(db, order, event, provider)
    refund = payments.request_refund(
        db, tenant, order.id, amount_minor=123, idempotency_key="partial"
    )
    review(db, order, refund, "approve", actor)
    confirmed = REFUND
    if channel == "wechat_native":
        refund.accepted_at = REFUND
        confirmed += timedelta(
            days=1
        )  # WeChat bills an accepted refund before its final settlement.
    ref = "503000000012345" if channel == "wechat_native" else refund.id.hex
    payments._apply_event(
        db,
        order,
        event.model_copy(
            update=dict(
                event_id="fixture-refund",
                kind="refund.succeeded",
                refund_id=refund.id,
                provider_reference=ref,
                amount_minor=123,
                occurred_at=confirmed,
            )
        ),
        provider,
    )
    waiting = new_order("pending")
    db.commit()
    day = PAID.date()
    second = REFUND.astimezone(finance.BEIJING).date()
    pay_row = ("2026-01-08 23:59:58", order.id.hex, trade, "12.34", None, None)
    refund_row = ("2026-01-09 00:00:02", order.id.hex, trade, "1.23", refund.id.hex, ref)
    files = {
        str(day): bill(channel, provider.merchant_id, [pay_row]),
        str(second): bill(channel, provider.merchant_id, [refund_row]),
    }
    scenario = "success"
    seen = []

    def gateway(req):
        nonlocal seen
        seen.append((req.url.host, req.url.scheme))
        if req.url.path == "/v3/billdownload/file" or req.url.path == "/downloadBillFile.resource":
            if channel == "wechat_native":
                assert "Authorization" in req.headers
            return httpx.Response(200, content=files[req.url.params["day"]])
        if channel == "wechat_native":
            assert req.url.path == "/v3/bill/tradebill" and req.url.params["bill_type"] == "ALL"
            assert "Authorization" in req.headers
            requested = req.url.params["bill_date"]
            data = {
                "download_url": "https://api.mch.weixin.qq.com/v3/billdownload/file?day="
                + requested,
                "hash_type": "SHA1",
                "hash_value": hashlib.sha1(files[requested]).hexdigest(),
            }
            if scenario == "invalid":
                data["hash_value"] = "0" * 40
            code = 200
            if scenario == "not_ready":
                data, code = {"code": "NO_STATEMENT_EXIST"}, 404
            if scenario == "permission":
                data, code = {"code": "NO_AUTH"}, 403
            raw, sig = signed(wechat_merchant[0], data)
            return httpx.Response(code, content=raw, headers=sig)
        fields = parse_qs(req.content.decode())
        method = fields["method"][0]
        assert method == "alipay.data.dataservice.bill.downloadurl.query"
        biz = json.loads(fields["biz_content"][0])
        assert biz["bill_type"] == "trade"
        data = {
            "code": "10000",
            "bill_download_url": "http://dwbillcenter.alipay.com/downloadBillFile.resource?day="
            + biz["bill_date"]
            + "&userId="
            + provider.merchant_id,
        }
        if scenario == "not_ready":
            data = {"code": "40004", "sub_code": "isp.bill_not_exist"}
        if scenario == "permission":
            data = {"code": "40006", "sub_code": "isv.insufficient-user-permissions"}
        return response(method, data, alipay_merchant, tamper=scenario == "invalid")

    proxy = SimpleNamespace(
        Client=lambda **opts: httpx.Client(transport=httpx.MockTransport(gateway), **opts),
        HTTPStatusError=httpx.HTTPStatusError,
        TimeoutException=httpx.TimeoutException,
        HTTPError=httpx.HTTPError,
    )
    monkeypatch.setattr(merchant_statements, "httpx", proxy)
    monkeypatch.setattr(alipay_checkout, "httpx", proxy)

    def run(d):
        result = finance.reconcile_day(db, actor, d, channel)
        db.commit()
        return result

    first = run(day)
    assert first["status"] == "completed" and first["statement_status"] == "verified"
    assert first["matched"][0]["journal_id"] == str(order.payment_tx_id)
    again = run(day)
    assert again["id"] != first["id"] and again["statement_sha256"] == first["statement_sha256"]
    assert again["matched"] == first["matched"]
    tomorrow = run(second)
    assert tomorrow["differences"] == [] and tomorrow["matched"][0]["journal_id"] == str(
        refund.refund_tx_id
    )
    assert tomorrow["totals"]["CNY"] == {
        "provider_received_minor": 0,
        "local_received_minor": 0,
        "provider_refunded_minor": 123,
        "local_refunded_minor": 123,
    }
    if channel == "alipay_page":
        empty_day = day - timedelta(days=1)
        zero = bill(channel, provider.merchant_id, [])
        files[str(empty_day)] = zero
        clean = run(empty_day)
        assert clean["status"] == "completed" and clean["statement_status"] == "verified"
        assert clean["source_count"] == clean["local_count"] == clean["difference_count"] == 0

        for options, reason in [
            ({"summary": "交易笔数,交易总额\n1,0.00"}, "汇总 1 笔，明细 0 笔"),
            ({"summary": "交易笔数,交易总额\n1,0.00", "end_marker": False}, "汇总 1 笔，明细 0 笔"),
            ({"detail": False}, "缺少交易明细"),
            ({"footer": ["#交易总笔数：1笔"]}, "尾部交易笔数不一致"),
            ({"summary": "门店,交易笔数,退款笔数\nA,0,1\n合计,0,1"}, "退款笔数不一致"),
            ({"summary": "交易笔数,交易总额\n"}, "汇总缺少"),
            ({"summary": "", "end_marker": False}, "无法确认明细完整"),
        ]:
            files[str(empty_day)] = bill(channel, provider.merchant_id, [], **options)
            invalid = run(empty_day)
            saved = finance.get_report(db, invalid["id"])
            assert saved["status"] == "needs_review"
            assert saved["statement_status"] == "invalid_statement"
            assert reason in saved["statement_message"]
            assert saved["source_count"] is None and saved["difference_count"] is None
        files[str(second)] = bill(
            channel,
            provider.merchant_id,
            [refund_row],
            summary="门店,交易笔数,退款笔数\nA,0,1\n合计,0,1",
            footer=["#交易总笔数：0笔", "#退款总笔数：1笔"],
        )
        assert run(second)["status"] == "completed"
        assert finance.get_report(db, clean["id"])["status"] == "completed"

    files[str(day)] = bill(channel, provider.merchant_id, [])
    local = run(day)["differences"][0]
    assert local["reasons"] == ["provider_entry_missing"] and local["order_id"] == str(order.id)
    other = str(uuid4())
    wrong = (*pay_row[:3], "12.33", None, None)
    files[str(day)] = bill(
        channel,
        provider.merchant_id,
        [
            wrong,
            wrong,
            (pay_row[0], waiting.id.hex, "OTHER-1", "3.31", None, None),
            (pay_row[0], other, "OTHER-2", "3.31", None, None),
        ],
    )
    with_differences = run(day)
    diff = {d["reference_id"]: d for d in with_differences["differences"]}
    assert {"amount_minor_mismatch", "multiple_provider_entries"} <= set(
        diff[str(order.id)]["reasons"]
    )
    assert diff[str(waiting.id)]["order_id"] == str(waiting.id)
    old = db.get(PaymentDifference, diff[str(waiting.id)]["id"])
    old.evidence = {k: v for k, v in old.evidence.items() if k != "order_id"}
    db.commit()
    restored = finance.get_report(db, with_differences["id"])
    assert next(d for d in restored["differences"] if d["id"] == old.id)["order_id"] == str(
        waiting.id
    )
    assert "order_id" not in old.evidence
    assert diff[other]["order_id"] is None
    assert diff[other]["reasons"] == ["internal_entry_missing"]
    for case, status in [
        ("not_ready", "not_ready"),
        ("permission", "permission_denied"),
        ("invalid", "invalid_statement"),
    ]:
        scenario = case
        report = run(day)
        assert report["statement_status"] == status and report["status"] != "completed"
        assert report["source_count"] is None and report["difference_count"] is None
    requests_before = len(seen)
    other_merchant = finance.reconcile_day(db, actor, day, channel, "another-merchant")
    assert other_merchant["merchant_id"] == "another-merchant"
    assert other_merchant["statement_status"] == "merchant_unavailable"
    assert len(seen) == requests_before
    assert finance.get_report(db, first["id"])["matched"] == first["matched"]
    assert all(scheme == "https" for _, scheme in seen)
    assert db.scalar(select(func.count(BillingLedgerTransaction.id))) == 2
    assert db.scalar(select(func.count(TenantSubscription.id))) == 0
