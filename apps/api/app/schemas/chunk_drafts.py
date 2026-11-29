from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.knowledge import PreviewChunk


class BaseSnapshot(BaseModel):
    snapshot: str = Field(min_length=1, max_length=180)


class DraftVersion(BaseSnapshot):
    revision: int = Field(ge=0)


class EditText(BaseModel):
    kind: Literal["edit"]
    chunk_id: UUID
    content: str = Field(min_length=1, max_length=8000)


class MergeNext(BaseModel):
    kind: Literal["merge"]
    chunk_id: UUID
    next_id: UUID


class SplitAt(BaseModel):
    kind: Literal["split"]
    chunk_id: UUID
    at: int = Field(gt=0)


class DraftChangeRequest(DraftVersion):
    change: Annotated[EditText | MergeNext | SplitAt, Field(discriminator="kind")]


class DraftState(BaseModel):
    id: UUID
    snapshot: str
    revision: int
    item_count: int
    candidate_status: str | None


class ArchivedDraft(DraftState):
    created_at: datetime
    published_by: UUID | None


class DraftPage(DraftState):
    items: list[PreviewChunk]


class ChangeText(BaseModel):
    id: UUID
    content: str


class DraftHistoryEntry(BaseModel):
    revision: int
    actor_id: UUID
    operation: str
    created_at: datetime
    before: list[ChangeText]
    after: list[ChangeText]
