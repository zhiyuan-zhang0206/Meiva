from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class MemoryNoteResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    title: str
    description: str | None
    tags: list[str]
    timestamp: str | None
    meiva_agent: str | None
    meiva_machine: str | None
    body: str
