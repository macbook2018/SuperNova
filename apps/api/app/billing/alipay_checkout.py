"""Alipay desktop checkout for a committed CNY order."""
import os

from fastapi import HTTPException

from app.billing.merchant_preflight import alipay_check
from app.billing.wechat_wire import _notify_url
from app.core.config import get_settings


class AlipayProvider:
    name = "alipay_page"

    def __init__(self, wire, notify_url):
        self.wire = wire
        self.merchant_id = wire.seller_id
        self.notify_url = _notify_url(notify_url, 256)

    def stage_instruction(self, db, order, refund=None):
        if refund is not None:
            raise HTTPException(409, detail="支付宝退款请联系商户处理")

    def checkout(self, order):
        if order.provider != self.name or order.merchant_id != self.merchant_id:
            raise HTTPException(409, detail="payment_merchant_mismatch")
        if order.state != "pending" or order.currency != "CNY":
            raise HTTPException(409, detail="请刷新订单状态")
        return {"order_id": order.id, "checkout_url": self.wire.checkout_url(
            order.id, order.amount_minor, notify_url=self.notify_url,
            subject="SuperNova 余额充值" if order.kind == "topup" else "SuperNova 套餐订阅",
        )}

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
