"""WeChat Native collection. Only verified merchant evidence can credit an order."""

import os
import re
from datetime import UTC, datetime, timedelta

import httpx
import segno
from fastapi import HTTPException

from app.billing.merchant_preflight import wechat_check
from app.billing.wechat_wire import _match, _notify_url
from app.core.config import get_settings


class NativeProvider:
    name = "wechat_native"

    def __init__(self, wire, notify_url):
        self.wire = wire
        self.merchant_id = wire.mch_id
        self.notify_url = _notify_url(notify_url, 255)

    def stage_instruction(self, db, order, refund=None):
        # Checkout uses the committed local order ID on every attempt.
        if refund is not None:
            raise HTTPException(409, detail="微信支付退款请通过商户财务流程处理")

    def _send(self, signed):
        try:
            with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
                response = client.request(
                    signed.method,
                    "https://api.mch.weixin.qq.com" + signed.path,
                    headers=signed.headers,
                    content=signed.body,
                )
            result = self.wire.verified_json(response.content, response.headers)
        except (httpx.HTTPError, ValueError, TypeError):
            raise HTTPException(502, detail="微信支付响应无法确认，请稍后查询原订单") from None
        if response.status_code != 200:
            raise HTTPException(502, detail="微信支付未接受请求，请查询原订单或核对商户配置")
        return result

    def checkout(self, order):
        if order.provider != self.name or order.merchant_id != self.merchant_id:
            raise HTTPException(409, detail="payment_merchant_mismatch")
        if order.state != "pending":
            raise HTTPException(409, detail="订单已结束，请刷新账单")
        now = datetime.now(UTC)
        saved = order.pricing_snapshot.get("wechat_checkout")
        if saved and datetime.fromisoformat(saved["expires_at"]) > now:
            url = saved["code_url"]
        else:
            result = self._send(
                self.wire.prepare_purchase(
                    order.id,
                    order.amount_minor,
                    "SuperNova 账户充值" if order.kind == "topup" else "SuperNova 客服订阅",
                    self.notify_url,
                    currency=order.currency,
                )
            )
            url = result.get("code_url")
            if not isinstance(url, str) or not re.fullmatch(
                r"weixin://wxpay/bizpayurl\?[^\s]{1,512}", url
            ):
                raise HTTPException(502, detail="微信支付未返回有效的扫码链接")
            order.pricing_snapshot = {
                **order.pricing_snapshot,
                "wechat_checkout": {
                    "code_url": url,
                    "expires_at": (now + timedelta(minutes=10)).isoformat(),
                },
            }
        return {
            "order_id": order.id,
            "amount_minor": order.amount_minor,
            "qr_image": segno.make_qr(url).svg_data_uri(scale=5),
        }

    def query(self, db, order):
        if order.state != "pending":
            return []
        result = self._send(self.wire.prepare_payment_query(order.id))
        try:
            _match(
                result, mchid=self.merchant_id, appid=self.wire.app_id, out_trade_no=order.id.hex
            )
            if result.get("trade_state") in {"CLOSED", "REVOKED", "PAYERROR"}:
                order.state = "failed"
                return []
            if result.get("trade_state") in {"NOTPAY", "USERPAYING"}:
                return []
            return [
                self.wire.payment_event(
                    result, "wx-query:" + order.id.hex, order.id, order.amount_minor, order.currency
                )
            ]
        except (TypeError, ValueError, KeyError):
            raise HTTPException(502, detail="微信查单结果与原订单不一致") from None


def get_native_provider() -> NativeProvider:
    settings = get_settings()
    if not settings.wechat_native_enabled:
        raise HTTPException(503, detail="微信扫码支付尚未启用")
    try:
        return NativeProvider(wechat_check(os.environ), settings.wechat_native_notify_url)
    except (TypeError, ValueError, OSError):
        raise HTTPException(503, detail="微信支付商户配置尚未就绪") from None
