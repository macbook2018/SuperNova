from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

PositiveMinor = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class BillingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderCreate(BillingInput):
    channel: Literal["alipay_page", "wechat_native"] | None = None
    kind: Literal["purchase", "renew", "upgrade", "downgrade", "topup"]
    plan_id: UUID | None = None
    amount_minor: PositiveMinor | None = None

    @model_validator(mode="after")
    def check_product(self):
        if self.kind == "topup":
            if self.amount_minor is None or self.plan_id is not None:
                raise ValueError("充值订单必须提供充值金额且不能指定套餐")
        elif self.plan_id is None or self.amount_minor is not None:
            raise ValueError("订阅订单必须指定套餐，价格由服务端确定")
        return self


class OrderRead(BaseModel):
    provider: str
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: str
    plan_id: UUID | None
    currency: str
    currency_exponent: int
    amount_minor: int
    refunded_minor: int
    state: str
    payment_tx_id: UUID | None
    provider_reference: str | None
    subscription_id: UUID | None
    pricing_snapshot: dict
    created_at: datetime
    paid_at: datetime | None


class OrderQueryRead(OrderRead):
    query_status: Literal["waiting", "not_found", "closed", "closed_review"] | None = None


class RefundCreate(BillingInput):
    amount_minor: PositiveMinor
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""


class RefundDecision(BillingInput):
    action: Literal["approve", "reject", "sync", "retry"]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""

    @model_validator(mode="after")
    def rejection_reason(self):
        if self.action == "reject" and not self.note:
            raise ValueError("请填写拒绝退款的原因")
        return self


class RefundRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_id: UUID
    amount_minor: int
    state: str
    origin: str
    refund_tx_id: UUID | None
    provider_reference: str | None
    created_at: datetime
    refunded_at: datetime | None
    reason: str | None
    review_note: str | None
    reviewed_at: datetime | None
    channel_message: str | None


class PolicyUpdate(BillingInput):
    overage_enabled: bool = Field(strict=True)
    overage_budget_minor: int = Field(strict=True, ge=0, le=2**63 - 1)
    overage_resource_codes: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        max_length=32
    )


class SubscriptionTermRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    plan_id: UUID
    status: str
    current_period_end: datetime
    cancel_at_period_end: bool


class PolicyRead(PolicyUpdate):
    alipay_page_enabled: bool
    wechat_native_enabled: bool
    simulator_enabled: bool
    last_subscription_term: SubscriptionTermRead | None
    currency: str
    currency_exponent: int
    overage_effective_at: datetime | None
    overage_collection_available: bool
    balance_minor: int
    pending_refunds_minor: int


class CancellationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: str
    cancel_at_period_end: bool
    current_period_end: datetime


class InvoiceCreate(BillingInput):
    order_id: UUID
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    tax_id: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None
    ) = None


class PaymentReconciliationCreate(BillingInput):
    business_date: date

    provider: Literal["simulator", "wechat_native", "alipay_page"] = "simulator"
    merchant_id: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None


class DifferenceReview(BillingInput):
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
