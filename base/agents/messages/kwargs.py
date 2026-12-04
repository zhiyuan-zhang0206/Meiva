from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict, TypeGuard

from base.lm.content import message_addl_kwargs
from base.lm.system_note import SYSTEM_NOTE_LEAD

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage


class MeivaMsgType(StrEnum):
    ATTACH = "attach"
    INBOUND = "inbound"
    SYSTEM_NOTE = "system_note"
    EXEC_OUTPUT = "exec_output"
    COMPACT_SUMMARY = "compact_summary"
    COMPACT_REQUEST = "compact_request"


class ExecStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    HALTED = "halted"
    NOT_RUN = "not_run"
    UNKNOWN = "unknown"


# meiva:note
# NoteTag is a closed cross-stack set: scripts/codegen/dump_frontend_constants.py generates its values into the frontend (constants-generated.ts), where every member renders as a lifecycle, memory or generic note marker, so a new member needs only its gateway timestamp classification. The value set itself is a wire contract, locked by value-set tests against silent renames.
# meiva:link base/agents/messages/docs/metadata-contracts.md
class NoteTag(StrEnum):
    SDK_HINT = "sdk_hint"
    AGENT_REPLY = "agent_reply"
    REPLY_VISIBILITY = "reply_visibility"
    NON_HUMAN_WAKE = "non_human_wake"
    COMPACT_REMINDER = "compact_reminder"
    COMPACT_FAILED = "compact_failed"
    HISTORY_DUMP = "history_dump"
    # meiva:note
    # Retained for historical checkpoints; no runtime hook emits this note.
    SILENT_IDLE_CONTINUE = "silent_idle_continue"
    MEMORY = "memory"
    MEMORY_WRITE_CHECK = "memory_write_check"
    TO_USER_SOFT_LIMIT = "to_user_soft_limit"
    LIFECYCLE_TERMINATE = "lifecycle_terminate"
    LIFECYCLE_RESTART = "lifecycle_restart"
    LIFECYCLE_RELEASE = "lifecycle_release"
    LIFECYCLE_INTERRUPT = "lifecycle_interrupt"
    LIFECYCLE_RESURRECT = "lifecycle_resurrect"
    LIFECYCLE_FORK = "lifecycle_fork"
    HEARTBEAT = "heartbeat"
    # meiva:note
    # Retained for historical checkpoints; no runtime hook emits this note.
    SECURITY = "security"
    CONTEXT = "context"
    # meiva:note
    # A harness turn died before it produced a single word, and the inbound that started it was
    # consumed by the queue's at-most-once rule. The note is the only place that loss is visible.
    TURN_LOST = "turn_lost"
    AGENT_ID = "agent_id"
    AGENT_MEMORY = "agent_memory"
    INHERITED_MEMORY = "inherited_memory"
    PROJECT_SKILLS = "project_skills"
    PRELOADED_SKILLS = "preloaded_skills"
    NEW_SKILLS = "new_skills"
    SKILL_RECALL = "skill_recall"
    EXEC_TIMEOUT = "exec_timeout"
    TIMEZONE = "timezone"
    SDK_EXPAND = "sdk_expand"
    WORKSPACE_HYGIENE = "workspace_hygiene"
    PERSONAL_DREAM = "personal_dream"
    AGENT_TERMINATED = "agent_terminated"
    # meiva:link base/agents/inbox/attention/README.md
    ATTENTION = "attention"
    # meiva:link gateway/agents/history/docs/epoch-timeline.md
    HARNESS_SWITCH = "harness_switch"


class MeivaUsage(TypedDict, total=False):
    model: str
    in_total: int
    out_total: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    cache_write_30m: int
    reasoning: int
    cost_usd: float
    price_miss: float
    price_hit: float
    price_out: float
    price_write_5m: float
    price_write_1h: float
    price_write_30m: float
    unpriced: int


class MeivaMessageKwargs(TypedDict, total=False):
    meiva_ephemeral_message_id: bool
    meiva_msg_type: str
    meiva_browser_send_id: str
    meiva_model_call_ms: int
    meiva_quote: dict[str, object]
    meiva_quote_body: str
    meiva_source: str
    meiva_inbound_id: int
    meiva_inbound_body_start: int
    meiva_created_at: str
    meiva_picked_up_at: str
    meiva_compact_id: str
    meiva_image_urls: list[str]
    meiva_image_dimensions: list[dict[str, int] | None]
    meiva_image_uploads: list[dict[str, object]]
    meiva_upload_files: list[dict[str, object]]
    meiva_note_tag: str
    meiva_exec_ms: int | None
    meiva_exec_status: str
    meiva_exec_started_at: str | None
    meiva_exec_body_start: int
    sdk_calls: list[dict[str, object]] | None
    meiva_reasoning_ms_by_block: dict[str, int]
    meiva_code_ms_by_block: dict[str, int]
    meiva_block_ended_at: dict[str, str]
    meiva_explicit_visibility: bool
    meiva_user_delivery_mode: str
    meiva_non_human_wake: bool
    meiva_usage: MeivaUsage


def _is_meiva_kwargs(value: dict[str, object]) -> TypeGuard[MeivaMessageKwargs]:
    return isinstance(value, dict)


def read_meiva_kwargs(msg: BaseMessage) -> MeivaMessageKwargs:
    kwargs = message_addl_kwargs(msg)
    if _is_meiva_kwargs(kwargs):
        return kwargs
    raise TypeError("message additional_kwargs must be a dict")


def kwargs_read_time(kwargs: MeivaMessageKwargs) -> str | None:
    return kwargs.get("meiva_picked_up_at") or kwargs.get("meiva_created_at")


def message_read_time(msg: BaseMessage) -> str | None:
    return kwargs_read_time(read_meiva_kwargs(msg))


# meiva:note
# COMPACT_SUMMARY_HEADER opens every replacement compact summary, inside the system note `compose_summary_message` wraps it in, and is the read side's classifier for the untagged summary HumanMessage; it is also the standing "a compaction just happened" signal, without which an agent re-reads a /compact order in the summary's verbatim tail and runs it again every turn. The string lives in the leaf message-contract module so gateway and insights callers import it without agent.graph.
# meiva:link base/agents/messages/docs/metadata-contracts.md
COMPACT_SUMMARY_HEADER = (
    "Your context was just compacted. The following is the summary of your own prior context:"
)

# meiva:note
# The opening marker summaries carried before the note had tags; stored summaries are
# immutable, so the classifier still recognizes them.
# meiva:link base/agents/messages/docs/metadata-contracts.md
_LEGACY_COMPACT_SUMMARY_PREFIX = "[system] "


def is_compact_summary_text(text: str) -> bool:
    # meiva:note
    # Whether the text is a replacement compact summary: the note that opens it. Accepts the
    # current wrapped form and the legacy opening of one written before the note had tags.
    # meiva:link base/agents/messages/docs/metadata-contracts.md
    stripped = text.removeprefix(SYSTEM_NOTE_LEAD).removeprefix(_LEGACY_COMPACT_SUMMARY_PREFIX)
    return stripped.startswith(COMPACT_SUMMARY_HEADER)
