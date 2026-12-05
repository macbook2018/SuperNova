from typing import Literal

from pydantic import BaseModel, ConfigDict


class LexicalModeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    algorithm: Literal["pg_trgm", "bm25_zh_v1"]


class LexicalIndexRead(BaseModel):
    algorithm: Literal["pg_trgm", "bm25_zh_v1"]
    effective_algorithm: Literal["pg_trgm", "bm25_zh_v1"]
    status: Literal["off", "empty", "building", "ready", "failed"]
    documents: int = 0
    ready_documents: int = 0
    failed_documents: int = 0
    indexed_chunks: int = 0
    total_chunks: int = 0
    tokenizer_version: str | None = None
    synonym_version: str | None = None
