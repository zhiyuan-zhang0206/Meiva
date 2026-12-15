from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field

from .agent_contract import Harness
from .runtime_event import MAX_SEQ, ConfirmedSeq, Seq

type LiveCursor = Annotated[str, Field(pattern=r"^[0-9a-f]{32}:(0|[1-9][0-9]{0,18})$")]
MAX_DRAFT_CHARS = 2_048
MAX_WATCH_EVENTS = 16


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class LiveSubagent(_Wire):
    agent: UUID7
    alias: ConfirmedSeq | None
    label: str | None
    status: Literal["running", "idling"]
    harness: Harness
    node: str
    model: str | None
    last_active_at: AwareDatetime | None
    display_to_user: bool
    active_shells_count: int = Field(default=0, ge=0)
    active_schedules_count: int = Field(default=0, ge=0)
    active_workers_count: int = Field(default=0, ge=0)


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


class ChatViewState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hidden: bool
    unread: bool
    seen_id: Seq
    manual_unread_revision: ConfirmedSeq | None


ChatViewAction = Literal[
    "set_chat_visibility", "advance_chat_seen", "mark_chat_unread", "clear_chat_unread"
]


def is_chat_view_action(action: str) -> bool:
    return action in get_args(ChatViewAction)


class _ChatViewWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1, max_length=256)]


class SetChatVisibility(_ChatViewWrite):
    action: Literal["set_chat_visibility"]
    hidden: bool


class AdvanceChatSeen(_ChatViewWrite):
    action: Literal["advance_chat_seen"]
    up_to_id: ConfirmedSeq


class MarkChatUnread(_ChatViewWrite):
    action: Literal["mark_chat_unread"]


class ClearChatUnread(_ChatViewWrite):
    action: Literal["clear_chat_unread"]
    observed_revision: ConfirmedSeq


type ChatViewWrite = Annotated[
    SetChatVisibility | AdvanceChatSeen | MarkChatUnread | ClearChatUnread,
    Field(discriminator="action"),
]
