"""Alipay desktop checkout for a committed CNY order."""

import os
import re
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
            result = self.signed_call(params)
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

    def signed_call(self, params):
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                self.wire.gateway,
                params={"charset": "utf-8"},
                data={k: v for k, v in params.items() if k != "charset"},
            )
            response.raise_for_status()
        return self.wire.verified_response(response.content, params["method"])

    def query(self, db, order):
        if order.payment_tx_id:
            return []
        if order.provider != self.name or order.merchant_id != self.merchant_id:
            raise HTTPException(409, detail="支付宝订单与当前商户不匹配")
        try:
            result = self.signed_call(self.wire.query_params(order.id))
        except httpx.TimeoutException:
            raise HTTPException(504, detail="支付宝查单超时，付款结果待确认，请重试") from None
        except httpx.HTTPError:
            raise HTTPException(502, detail="支付宝连接失败，付款结果待确认，请重试") from None
        except (InvalidSignature, KeyError, ValueError, TypeError):
            raise HTTPException(502, detail="支付宝查单响应验签失败，未确认到账") from None
        if result.get("code") != "10000":
            if result.get("sub_code") == "ACQ.TRADE_NOT_EXIST":
                order.query_status = "not_found"
                return []
            raise HTTPException(502, detail="支付宝尚未确认交易，请稍后重试")
        # Direct merchants query with their own signed app and the unique merchant order number.
        # The ordinary trade.query response does not always echo seller_id or app_id.
        if (
            result.get("out_trade_no") != order.id.hex
            or result.get("seller_id", self.merchant_id) != self.merchant_id
            or result.get("app_id", self.wire.app_id) != self.wire.app_id
            or result.get("auth_app_id", self.wire.app_id) != self.wire.app_id
        ):
            raise HTTPException(502, detail="支付宝查单返回的商户或订单号不符")
        amount = result.get("total_amount")
        if (
            order.currency != "CNY"
            or result.get("trans_currency", "CNY") != "CNY"
            or result.get("currency", "CNY") != "CNY"
            or not isinstance(amount, str)
            or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", amount)
            or Decimal(amount) * 100 != order.amount_minor
        ):
            raise HTTPException(502, detail="支付宝查单金额或币种与订单不符，未确认到账")
        state = result.get("trade_status")
        if state == "WAIT_BUYER_PAY":
            order.query_status = "waiting"
            return []
        if state == "TRADE_CLOSED":
            if result.get("send_pay_date"):
                order.query_status = "closed_review"
            else:
                order.query_status = "closed"
                order.state = "failed"
            return []
        if state not in {"TRADE_SUCCESS", "TRADE_FINISHED"}:
            raise HTTPException(502, detail="支付宝交易状态无法确认")
        trade = result.get("trade_no", "")
        if (
            not isinstance(trade, str)
            or not re.fullmatch(r"[0-9]{1,64}", trade)
            or (order.provider_reference and trade != order.provider_reference)
        ):
            raise HTTPException(502, detail="支付宝查单返回的交易流水号不符")
        try:
            paid_at = (
                _parse_time(result["send_pay_date"])
                if result.get("send_pay_date")
                else datetime.now(UTC)
            )
        except (ValueError, TypeError):
            raise HTTPException(502, detail="支付宝查单付款时间无效") from None
        if not result.get("send_pay_date"):
            order.pricing_snapshot = {**order.pricing_snapshot, "alipay_query_time_estimated": True}
        return [
            ProviderEvent(
                event_id=f"ali-query:{trade}",
                kind="payment.succeeded",
                merchant_id=self.merchant_id,
                order_id=order.id,
                amount_minor=order.amount_minor,
                currency=order.currency,
                provider_reference=trade,
                occurred_at=paid_at,
            )
        ]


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
