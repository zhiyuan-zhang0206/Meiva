from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict, TypeGuard

from base.lm.prompt_tags import CONTEXT_SUMMARY_TAG
from meiva_harness.lm.content import message_addl_kwargs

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
    meiva_quote: dict[str, object]
    meiva_quote_body: str
    meiva_source: str
    meiva_inbound_id: int
    meiva_inbound_body_start: int
    meiva_created_at: str
    meiva_picked_up_at: str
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
# COMPACT_SUMMARY_HEADER opens every replacement compact summary, inside the `<context-summary>` envelope `compose_summary_message` wraps it in, and is the read side's classifier for the untagged summary HumanMessage; it is also the standing "a compaction just happened" signal, without which an agent re-reads a /compact order in the summary's verbatim tail and runs it again every turn. The string lives in the leaf message-contract module so gateway and insights callers import it without meiva_harness.agent.graph.
# meiva:link base/agents/messages/docs/metadata-contracts.md
COMPACT_SUMMARY_HEADER = (
    "Your context was just compacted. The following is the summary of your own prior context:"
)


def is_compact_summary_text(text: str) -> bool:
    # meiva:note
    # Whether the text is a replacement compact summary: the `<context-summary>` opening and header.
    # meiva:link base/agents/messages/docs/metadata-contracts.md
    return text.removeprefix(CONTEXT_SUMMARY_TAG.lead).startswith(COMPACT_SUMMARY_HEADER)
