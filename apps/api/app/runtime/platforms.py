from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.models.bot_runtime import BotInstance


class RuntimePlatformBinding(BaseModel):
    """One server-assigned channel/source binding in runtime.json platforms[]."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    platform: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    channel_account_id: UUID
    source_account_id: UUID
    credential_ref: str = Field(min_length=1, max_length=255)
    config_version: int = Field(ge=1)


def runtime_platforms(db: Session, bot: BotInstance) -> tuple[RuntimePlatformBinding, ...]:
    """Phase 8 supplies enabled bindings scoped by bot.tenant_id and bot.id here.

    Until a channel registry is installed, both runtime config and event validation
    see the same empty binding list. Runtime-supplied identifiers are never authoritative.
    """
    return ()
