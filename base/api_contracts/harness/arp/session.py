"""ARP session events."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from pydantic import PositiveInt, with_config

from base.api_contracts.harness.results import CallUsage, Count, InboxId
from base.api_contracts.harness.version import ARP_CONFIG, Nonempty


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class SessionStarted:
    session_id: Nonempty
    model: str | None
    cwd: str | None
    api_key_source: str | None = None
    resumed: bool | None = field(default=None, kw_only=True)
    turn_id: str | None = None
    # Whether the resumed window still holds MMHR's standing context; None when the harness cannot tell.
    standing_context: bool | None = field(default=None, kw_only=True)
    type: Literal["session_started"] = field(default="session_started", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class SessionBound:
    agent_id: InboxId
    session_id: str
    resumed: bool
    turn_id: str | None = None
    type: Literal["session_bound"] = field(default="session_bound", kw_only=True)


# meiva:note
# The CLI compacted its own context: what the agent was told earlier, the host's standing
# instructions included, may now exist only as a summary. Claude reports it as a
# `compact_boundary` system message and Codex as a completed `contextCompaction` item;
# Antigravity reports it as a completed `CHECKPOINT` transcript row, which the adapter emits
# live as the file grows.
# meiva:link base/lm/harness/docs/harness.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ContextCompacted:
    turn_id: str | None = None
    command_id: PositiveInt | None = None
    type: Literal["context_compacted"] = field(default="context_compacted", kw_only=True)


# meiva:note
# How full the CLI says its context is: `used_tokens` is the whole prompt it just sent (cache
# reads and writes included) and `window_tokens` is the model's context window when the CLI
# reports one. Each adapter reads only its provider's own signal — Claude's per-message usage
# and result `model_usage.contextWindow`, Codex's `thread/tokenUsage/updated` `last.totalTokens`
# and `modelContextWindow`, and Antigravity's ACP `usage_update` `used`/`size`.
# meiva:link base/lm/harness/docs/harness.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ContextUsage:
    used_tokens: Count
    window_tokens: PositiveInt | None = None
    turn_id: str | None = None
    generation: int = 0
    type: Literal["context_usage"] = field(default="context_usage", kw_only=True)


# meiva:note
# One model call has finished. The Meiva Harness sends this for every call of its session, in or
# outside a turn: the main model, a compaction summary, skill recall. Usage reaches the Host this
# way and in `RecordBatch.calls`, never from the messages of a turn.
# meiva:link meiva_harness/lm/usage/README.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ModelCallFinished:
    call: CallUsage
    type: Literal["model_call_finished"] = field(default="model_call_finished", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class CompactionFailed:
    command_id: PositiveInt
    error: Nonempty
    type: Literal["compaction_failed"] = field(default="compaction_failed", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class RateLimitObserved:
    status: str
    utilization: float | None
    resets_at: int | None
    rate_limit_type: str | None
    turn_id: str | None = None
    session_id: str | None = None
    account_key: str | None = None
    type: Literal["rate_limit_observed"] = field(default="rate_limit_observed", kw_only=True)


# meiva:note
# The provider rerouted a turn or session to a different model mid-flight (e.g. Codex `model/rerouted`).
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ModelRerouted:
    from_model: str | None
    to_model: Nonempty
    reason: str | None = None
    turn_id: str | None = None
    session_id: str | None = None
    type: Literal["model_rerouted"] = field(default="model_rerouted", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class SessionClosed:
    reason: str
    turn_id: str | None = None
    type: Literal["session_closed"] = field(default="session_closed", kw_only=True)


# meiva:note
# The session itself failed. It cannot name a turn, and no reader may infer one.
# meiva:link base/lm/harness/docs/attribution.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class SessionFailed:
    error: Nonempty
    stream_end: StreamEnd | None = None
    type: Literal["session_failed"] = field(default="session_failed", kw_only=True)


# meiva:note
# Provider output that belongs to no turn this session ran: a terminal message the
# provider produced on its own initiative — the CLI's own answer to a background
# task that finished while the agent was idle, a completion for a turn this session
# never started, a result the protocol cannot attribute. It is not a turn boundary
# and not a failure: it is content the agent has not necessarily seen, so the
# session hands it to its sink, which delivers it the way any other inbound is
# delivered. `source` is the provider's own name for it; `text` is what the agent
# should read.
# meiva:link base/lm/harness/docs/attribution.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class UnsolicitedOutput:
    source: str
    text: str
    type: Literal["unsolicited_output"] = field(default="unsolicited_output", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class StreamEnd:
    reason: StreamEndReason
    generation: int = 0
    exit_code: int | None = None


class StreamEndReason(StrEnum):
    CLEAN_EOF = "clean_eof"
    UNKNOWN_EOF = "unknown_eof"
    PROTOCOL_ERROR = "protocol_error"
    PROCESS_ERROR = "process_error"
    CONFIGURATION_ERROR = "configuration_error"


def eof_reason(exit_code: int | None) -> StreamEndReason:
    if exit_code is None:
        return StreamEndReason.UNKNOWN_EOF
    return StreamEndReason.CLEAN_EOF if exit_code == 0 else StreamEndReason.PROCESS_ERROR


UnsolicitedSink = Callable[[UnsolicitedOutput], None]
