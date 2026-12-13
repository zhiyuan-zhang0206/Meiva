from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .runtime_event import MAX_SEQ, ConfirmedSeq

type LiveCursor = Annotated[str, Field(pattern=r"^[0-9a-f]{32}:(0|[1-9][0-9]{0,18})$")]
MAX_DRAFT_CHARS = 2_048
MAX_WATCH_EVENTS = 16


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class LiveWatch(_Wire):
    cursor: LiveCursor | None


class RuntimeDraft(_Wire):
    kind: Literal["runtime_draft"] = "runtime_draft"
    inbox_id: ConfirmedSeq
    block: Annotated[int, Field(ge=0, le=63)]
    index: Annotated[int, Field(ge=0, le=MAX_SEQ)]
    text: Annotated[str, Field(min_length=1, max_length=MAX_DRAFT_CHARS)]


class TimelineHead(_Wire):
    kind: Literal["timeline_head"] = "timeline_head"


type LiveChatEvent = Annotated[RuntimeDraft | TimelineHead, Field(discriminator="kind")]


class LiveWatchPage(_Wire):
    cursor: LiveCursor
    reset: bool = False
    events: Annotated[tuple[LiveChatEvent, ...], Field(max_length=MAX_WATCH_EVENTS)] = ()
