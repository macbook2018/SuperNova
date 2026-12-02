from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Platform = Literal["wechat", "wecom_kf"]
Mode = Literal["wextool", "astrbot", "official"]
AccountName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Identifier = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=255, pattern=r"^[^\s\p{Cc}]+$"
    ),
]
GroupId = Annotated[
    str, StringConstraints(min_length=10, max_length=255, pattern=r"^[^\s\p{Cc}]+@chatroom$")
]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GroupRule(StrictModel):
    enabled: bool = True
    require_at: bool = False
    keywords: list[Keyword] = Field(default_factory=list, max_length=32)
    allowlist: list[Identifier] = Field(default_factory=list, max_length=64)
    prevent_self_reply: bool = True


Rules = Annotated[dict[GroupId, GroupRule], Field(max_length=64)]


class ChannelCreate(StrictModel):
    name: AccountName
    platform: Platform
    mode: Mode
    account_wxid: Identifier
    persona_id: UUID
    api_key_id: UUID | None = None
    private_enabled: bool = True
    prevent_self_reply: bool = True
    group_rules: Rules = Field(default_factory=dict)


class ChannelUpdate(StrictModel):
    name: AccountName | None = None
    mode: Mode | None = None
    persona_id: UUID | None = None
    api_key_id: UUID | None = None
    private_enabled: bool | None = None
    prevent_self_reply: bool | None = None
    group_rules: Rules | None = None

    @field_validator("*", mode="before")
    @classmethod
    def reject_explicit_null(cls, value):
        if value is None:
            raise ValueError("渠道配置不能设为空值")
        return value


class ChannelRead(StrictModel):
    id: UUID
    source_account_id: UUID
    account_wxid: str
    name: str
    platform: Platform
    mode: Mode
    persona_id: UUID
    persona_slug: str
    api_key_id: UUID
    enabled: bool
    status: Literal["stopped", "waiting", "connected", "error", "unavailable"]
    last_error_code: str | None
    last_error_at: datetime | None
    last_activity_at: datetime | None
    received_count: int
    sent_count: int
    failed_count: int
    private_enabled: bool
    prevent_self_reply: bool
    group_rules: Rules
    can_manage: bool
    audio_missing: list[str]
