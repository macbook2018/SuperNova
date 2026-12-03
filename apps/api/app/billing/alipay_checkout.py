"""Alipay desktop checkout for a committed CNY order."""

import os
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import httpx
from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException

from app.billing.alipay_wire import _parse_time
from app.billing.merchant_preflight import alipay_check
from app.billing.payment_provider import ProviderEvent
from app.billing.wechat_wire import _notify_url
from app.core.config import get_settings


class AlipayProvider:
    name = "alipay_page"

    def __init__(self, wire, notify_url):
        self.wire = wire
        self.merchant_id = wire.seller_id
        self.notify_url = _notify_url(notify_url, 256)

    def stage_instruction(self, db, order, refund=None):
        pass

    def process_refund(self, order, refund, *, submit):
        params = (
            self.wire.refund_params(order.id, refund.id, refund.amount_minor)
            if submit
            else self.wire.refund_query_params(order.id, refund.id)
        )
        try:
            with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
                response = client.post(
                    self.wire.gateway,
                    params={"charset": "utf-8"},
                    data={k: v for k, v in params.items() if k != "charset"},
                )
                response.raise_for_status()
            result = self.wire.verified_response(response.content, params["method"])
            if result.get("code") != "10000":
                raise HTTPException(502, detail="支付宝尚未确认退款，请查询或重试原退款单")
            if (
                result.get("out_trade_no") != order.id.hex
                or result.get("trade_no") != order.provider_reference
            ):
                raise ValueError("wrong original trade")
            if submit:
                # refund_fee is cumulative for the payment. Confirm this individual refund by query.
                return None, "支付宝已受理，正在核对本笔退款"
            if result.get("out_request_no") != refund.id.hex:
                raise ValueError("wrong refund request")
            if result.get("refund_status") != "REFUND_SUCCESS":
                return None, "支付宝尚未确认本笔退款到账"
            if Decimal(str(result["refund_amount"])) * 100 != refund.amount_minor:
                raise ValueError("wrong refund amount")
            if (
                result.get("total_amount") is not None
                and Decimal(str(result["total_amount"])) * 100 != order.amount_minor
            ):
                raise ValueError("wrong original amount")
            if result.get("refund_currency", "CNY") != "CNY":
                raise ValueError("wrong refund currency")
            paid_at = result.get("gmt_refund_pay")
            return ProviderEvent(
                event_id=f"ali-refund:{refund.id.hex}",
                kind="refund.succeeded",
                merchant_id=self.merchant_id,
                order_id=order.id,
                refund_id=refund.id,
                amount_minor=refund.amount_minor,
                currency=order.currency,
                provider_reference=refund.id.hex,
                occurred_at=_parse_time(paid_at) if paid_at else datetime.now(UTC),
            ), ""
        except (
            httpx.HTTPError,
            ValueError,
            InvalidOperation,
            InvalidSignature,
            KeyError,
            TypeError,
        ):
            raise HTTPException(502, detail="支付宝退款结果尚未核实，请查询原退款单") from None

    def checkout(self, order):
        if order.provider != self.name or order.merchant_id != self.merchant_id:
            raise HTTPException(409, detail="payment_merchant_mismatch")
        if order.state != "pending" or order.currency != "CNY":
            raise HTTPException(409, detail="请刷新订单状态")
        return {
            "order_id": order.id,
            "checkout_url": self.wire.checkout_url(
                order.id,
                order.amount_minor,
                notify_url=self.notify_url,
                subject="SuperNova 余额充值" if order.kind == "topup" else "SuperNova 套餐订阅",
            ),
        }

    def query(self, db, order):
        # The UI reads the state settled by the signed notification.
        raise HTTPException(409, detail="支付宝订单请刷新查看到账状态")


def get_alipay_provider() -> AlipayProvider:
    settings = get_settings()
    if not settings.alipay_page_enabled:
        raise HTTPException(503, detail="支付宝支付尚未启用")
    if os.getenv("SUPERNOVA_ALIPAY_ENVIRONMENT") != "production":
        raise HTTPException(503, detail="正式支付宝收款需要正式应用")
    try:
        return AlipayProvider(alipay_check(os.environ), settings.alipay_notify_url)
    except (TypeError, ValueError, OSError):
        raise HTTPException(503, detail="支付宝商户配置尚未就绪") from None
