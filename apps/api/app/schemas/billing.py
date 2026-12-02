from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.billing.money import currency_minor_unit_exponent

ResourceCode = Literal[
    "ai_points",
    "persona_slots",
    "api_requests",
    "platform_model_requests",
    "platform_input_tokens",
    "platform_output_tokens",
]


class BillingPlanEntitlementCreate(BaseModel):
    resource_code: ResourceCode
    unit: str = Field(min_length=1, max_length=40)
    included_units: int = Field(ge=0)
    hard_limit_units: int | None = Field(default=None, ge=0)
    overage_rate_minor_per_unit: Decimal = Field(ge=0, max_digits=24, decimal_places=10)
    overage_behavior: Literal["block", "prepaid"] = "block"

    @field_validator("unit")
    @classmethod
    def trim_unit(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("unit 不能为空")
        return value

    @model_validator(mode="after")
    def validate_limit(self):
        if self.hard_limit_units is not None and self.hard_limit_units < self.included_units:
            raise ValueError("hard_limit_units 不能小于 included_units")
        return self


class BillingPlanCreate(BaseModel):
    code: str = Field(min_length=2, max_length=48, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=100)
    billing_interval: Literal["month", "year"]
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    effective_from: datetime | None = None
    effective_until: datetime | None = None
    currency_exponent: int | None = Field(default=None, ge=0, le=4)
    subscription_price_minor: int = Field(ge=0)
    status: Literal["draft", "active"] = "draft"
    entitlements: list[BillingPlanEntitlementCreate] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("套餐名称不能为空")
        return value

    @model_validator(mode="after")
    def unique_resources(self):
        if self.effective_from is not None and self.effective_from.tzinfo is None:
            raise ValueError("套餐生效时间必须包含时区")
        if self.effective_until is not None and (
            self.effective_until.tzinfo is None
            or self.effective_until <= (self.effective_from or datetime.now(UTC))
        ):
            raise ValueError("套餐结束销售时间必须含时区且晚于生效时间")
        if self.currency_exponent not in (None, currency_minor_unit_exponent(self.currency)):
            raise ValueError("套餐精度与该币种的钱包最小单位不一致")
        codes = [item.resource_code for item in self.entitlements]
        if len(codes) != len(set(codes)):
            raise ValueError("同一套餐内资源权益不能重复")
        if {"ai_points", "persona_slots"}.intersection(codes):
            if set(codes) != {"ai_points", "persona_slots"} or self.currency != "CNY":
                raise ValueError("AI 套餐须使用人民币并同时配置人格数和每月点数")
            points = next(item for item in self.entitlements if item.resource_code == "ai_points")
            if (points.overage_behavior != "prepaid" or points.hard_limit_units is not None
                    or points.overage_rate_minor_per_unit != Decimal("0.0008")):
                raise ValueError("AI 超额使用预付余额，每百万点 8 元")
        return self


class BillingPlanEntitlementRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    resource_code: str
    unit: str
    included_units: int
    hard_limit_units: int | None
    overage_rate_minor_per_unit: Decimal
    overage_behavior: str


class BillingPlanRead(BaseModel):
    id: UUID
    code: str
    revision: int
    name: str
    billing_interval: str
    currency: str
    effective_from: datetime | None = None
    effective_until: datetime | None = None
    currency_exponent: int
    subscription_price_minor: int
    status: str
    entitlements: list[BillingPlanEntitlementRead]
    created_at: datetime


class TenantSubscriptionCreate(BaseModel):
    plan_id: UUID
    current_period_start: datetime
    current_period_end: datetime
    status: Literal["active", "trialing"] = "active"

    @model_validator(mode="after")
    def validate_period(self):
        if self.current_period_start.tzinfo is None or self.current_period_end.tzinfo is None:
            raise ValueError("订阅周期时间必须包含时区")
        if self.current_period_end <= self.current_period_start:
            raise ValueError("订阅结束时间必须晚于开始时间")
        return self


class TenantSubscriptionRead(BaseModel):
    id: UUID
    tenant_id: UUID
    plan_id: UUID
    plan_code: str
    plan_name: str
    status: str
    current_period_start: datetime
    current_period_end: datetime
    cancel_at_period_end: bool
    created_at: datetime


class BillingResourceUsageRead(BaseModel):
    resource_code: str
    unit: str
    included_units: int
    hard_limit_units: int | None
    used_units: int
    reserved_units: int = 0
    remaining_units: int
    overage_behavior: str


class BillingEntitlementsRead(BaseModel):
    legacy_unmetered: bool
    subscription: TenantSubscriptionRead | None
    resources: list[BillingResourceUsageRead]



class BillingReconciliationRunCreate(BaseModel):
    period_start: datetime
    period_end: datetime

    @model_validator(mode="after")
    def validate_period(self):
        if self.period_start.tzinfo is None or self.period_end.tzinfo is None:
            raise ValueError("对账周期时间必须包含时区")
        if self.period_end <= self.period_start:
            raise ValueError("对账结束时间必须晚于开始时间")
        return self


class BillingReservationSettlement(BaseModel):
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    reason: str = Field(min_length=5, max_length=500)

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 5:
            raise ValueError("人工结算原因至少需要 5 个字符")
        return value


class BillingReservationRelease(BaseModel):
    reason: str = Field(min_length=5, max_length=500)

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 5:
            raise ValueError("人工处理原因至少需要 5 个字符")
        return value


class BillingReconciliationRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    period_start: datetime
    period_end: datetime
    status: str
    report_json: dict
    created_by_user_id: UUID | None
    completed_at: datetime | None
    created_at: datetime


class BillingShadowUsageSummaryRead(BaseModel):
    period_start: datetime
    period_end: datetime
    currency: str
    minor_unit_exponent: int
    estimated_amount_minor: Decimal
    shadow_rated_items: int
    platform_input_tokens: int
    platform_output_tokens: int
    byok_input_tokens: int
    byok_output_tokens: int
    unrated_events: int
    unknown_reservations: int


class BillingLedgerPostingRead(BaseModel):
    account_kind: str
    amount_minor: int


class BillingLedgerTransactionRead(BaseModel):
    id: UUID
    kind: str
    mode: str
    currency: str
    reference_id: str | None
    created_at: datetime
    postings: list[BillingLedgerPostingRead]
