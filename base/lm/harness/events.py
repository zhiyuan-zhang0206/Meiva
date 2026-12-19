from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal


@dataclass(frozen=True, slots=True)
class SessionStarted:
    session_id: str
    model: str | None
    cwd: str | None
    api_key_source: str | None = None
    turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class SessionBound:
    agent_id: int
    session_id: str
    resumed: bool
    turn_id: str | None = None


# meiva:note
# The CLI compacted its own context: what the agent was told earlier, the host's standing
# instructions included, may now exist only as a summary. Claude reports it as a
# `compact_boundary` system message and Codex as a completed `contextCompaction` item;
# Antigravity reports it as a completed `CHECKPOINT` transcript row, which the adapter emits
# live as the file grows.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True, slots=True)
class ContextCompacted:
    turn_id: str | None = None


# meiva:note
# How full the CLI says its context is: `used_tokens` is the whole prompt it just sent (cache
# reads and writes included) and `window_tokens` is the model's context window when the CLI
# reports one. Each adapter reads only its provider's own signal — Claude's per-message usage
# and result `model_usage.contextWindow`, Codex's `thread/tokenUsage/updated` `last.totalTokens`
# and `modelContextWindow`, and Antigravity's ACP `usage_update` `used`/`size`.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True, slots=True)
class ContextUsage:
    used_tokens: int
    window_tokens: int | None = None
    turn_id: str | None = None
    generation: int = 0


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    turn_id: str
    text: str
    block: str | None = None


@dataclass(frozen=True, slots=True)
class ReasoningText:
    turn_id: str
    text: str
    block: str | None = None
    already_streamed: bool = False


@dataclass(frozen=True, slots=True)
class TextDelta:
    turn_id: str
    text: str
    block: str | None = None
    reply_evidence: Literal["codex_final_answer", "agy_foreground_record"] | None = None


@dataclass(frozen=True, slots=True)
class TextBlockCompleted:
    turn_id: str
    block: str
    kind: Literal["reasoning", "reply"]


@dataclass(frozen=True, slots=True)
class AssistantText:
    turn_id: str
    text: str
    input_keys: tuple[str, ...] = ()
    generation: int = 0
    block: str | None = None
    already_streamed: bool = False
    record_only: bool = False


# meiva:note
# A populated `parent_tool_use_id` identifies a child frame at the consumer boundary.
# The provider adapters emit parent tools with this field unset.
# meiva:link base/lm/harness/docs/subagent-text.md
@dataclass(frozen=True, slots=True)
class ToolUse:
    turn_id: str
    tool_use_id: str
    name: str
    tool_input: dict[str, object]
    parent_tool_use_id: str | None = None
    block: str | None = None
    record_input_key: str | None = field(default=None, kw_only=True, repr=False)


@dataclass(frozen=True, slots=True)
class ToolResult:
    turn_id: str
    tool_use_id: str
    is_error: bool
    content: str
    parent_tool_use_id: str | None = None
    block: str | None = None


def command_output_text(output: str, exit_code: int | None) -> str:
    if exit_code is None or exit_code == 0:
        return output
    return f"Exit status {exit_code}\n{output}".rstrip()


@dataclass(frozen=True, slots=True)
class RateLimitObserved:
    status: str
    utilization: float | None
    resets_at: int | None
    rate_limit_type: str | None
    turn_id: str | None = None
    session_id: str | None = None


# meiva:note
# `input_tokens` is the whole input a turn was billed for, cache reads and cache
# writes included; the two cache fields are the subsets that priced differently.
# That is the shape `base/lm/pricing.quote` requires, and it is the one LangChain
# hands the built-in runtime. Providers disagree on the raw field — Anthropic
# reports the uncached remainder, OpenAI already totals — so each adapter folds
# its provider's numbers into this shape at its mapping boundary, and every
# consumer downstream can add them up without asking which harness produced them.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
        )


@dataclass(frozen=True, slots=True)
class ProviderRecordProjection:
    file_id: tuple[int, int]
    input_key: str
    input_row: tuple[int, str]
    planner_rows: tuple[tuple[int, str], ...]
    steered_rows: tuple[tuple[str, int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TurnCompleted:
    turn_id: str
    session_id: str | None
    text: str
    subtype: str
    is_error: bool
    interrupted: bool
    stop_reason: str | None
    num_turns: int
    duration_ms: int
    usage: Usage
    cost_usd: float | None
    cumulative_cost_usd: float | None
    permission_denials: tuple[str, ...]
    steps: tuple[Usage, ...] = ()
    # meiva:note
    # A failed API call is reported as `is_error=True` with `subtype="success"` and this status
    # (`api_error_status`), per the Claude SDK's own ResultMessage. Carried to the fault message so a
    # 400 is named as one instead of being reported as a successful stop.
    api_error_status: int | None = None
    errors: tuple[str, ...] = ()
    # meiva:note
    # The process generation the turn ended under (see `InputReceived`). 0 means the adapter
    # does not stamp generations yet.
    generation: int = 0
    # meiva:note
    # Error category from an API-error assistant frame (such as Claude's `<synthetic>`
    # `authentication_failed` frame) when the trailing result carries `errors=[]` and
    # `subtype="success"`.
    error_code: str | None = None
    usage_uncertain: bool = False
    record_projection: ProviderRecordProjection | None = None


@dataclass(frozen=True, slots=True)
class SessionClosed:
    reason: str
    turn_id: str | None = None


# meiva:note
# A failure says what it knows about ownership, and nothing more. One
# `SessionFaulted(error, turn_id=None)` used to say both "this turn failed" and
# "the session failed", and its `turn_id=None` meant "whichever turn is running" —
# which is how an idle session's failure was read as the next turn's own outcome
# (#5663). The two events below cannot express that: a turn-scoped failure names
# its turn, and a session failure has nowhere to put one.
# This class is the retired spelling they join. An adapter that has not migrated
# still constructs it — `error` plus an optional `turn_id` — and a reader that has
# not migrated still filters for it with `isinstance`; both keep working, because
# the constructor keeps the old shape and it is the base of the two below. What
# changed is what `turn_id=None` means: nothing. It no longer reaches a turn, and
# a failure that names none can only end the session it came from. Each adapter
# moves to the two names below in its own change, and this class goes with the last.
# meiva:link base/lm/harness/docs/harness.md
class SessionFaulted:
    def __init__(self, error: str, turn_id: str | None = None) -> None:
        self.error = error
        self.turn_id = turn_id


# meiva:note
# One turn failed, and this event names it, so only that turn can be ended by it.
# meiva:link base/lm/harness/docs/attribution.md
class HarnessQuotaExhaustedError(RuntimeError):
    def __init__(
        self, detail: str, *, resets_at: datetime | None = None, replayable: bool = False
    ) -> None:
        super().__init__(detail)
        self.resets_at = resets_at
        self.replayable = replayable


@dataclass(frozen=True, slots=True)
class TurnFaulted(SessionFaulted):
    turn_id: str
    error: str
    quota: HarnessQuotaExhaustedError | None = None


class StreamEndReason(StrEnum):
    CLEAN_EOF = "clean_eof"
    UNKNOWN_EOF = "unknown_eof"
    PROTOCOL_ERROR = "protocol_error"
    PROCESS_ERROR = "process_error"


@dataclass(frozen=True, slots=True)
class StreamEnd:
    reason: StreamEndReason
    parked_turn_id: str | None = None
    generation: int = 0
    exit_code: int | None = None


def eof_reason(exit_code: int | None) -> StreamEndReason:
    if exit_code is None:
        return StreamEndReason.UNKNOWN_EOF
    return StreamEndReason.CLEAN_EOF if exit_code == 0 else StreamEndReason.PROCESS_ERROR


# meiva:note
# The session itself failed. It cannot name a turn, and no reader may infer one.
# meiva:link base/lm/harness/docs/attribution.md
@dataclass(frozen=True, slots=True)
class SessionFailed(SessionFaulted):
    error: str
    stream_end: StreamEnd | None = None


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
@dataclass(frozen=True, slots=True)
class UnsolicitedOutput:
    source: str
    text: str


# meiva:note
# The unified delivery vocabulary: what became of each input the session was handed, and which
# turns the harness ran. Every adapter translates its own protocol frames into exactly these events,
# so a consumer reads one contract. Inputs are identified by the caller's own `key`; a turn is named
# by the session's `turn_id`. Every event carries the process `generation` (1 for the first process a
# session starts, +1 for every respawn) and an adapter drops a frame that a previous generation's
# process emits late, so a consumer never sees a stale process speak.
# Two acknowledgements are different facts: `InputReceived` says the harness process has the input;
# `InputInContext` says it is a message the model can see, attributed to a turn. A turn ending is not a
# settlement: an input is settled only by `InputInContext`, `InputRejected` or `InputLost`.
# meiva:link base/lm/harness/docs/delivery.md
class AckSignal(StrEnum):
    STRONG = "strong"
    WEAK = "weak"


@dataclass(frozen=True, slots=True)
class InputReceived:
    key: str
    signal: AckSignal
    generation: int


@dataclass(frozen=True, slots=True)
class InputInContext:
    key: str
    turn_id: str
    generation: int


@dataclass(frozen=True, slots=True)
class InputRejected:
    key: str
    reason: str
    generation: int


@dataclass(frozen=True, slots=True)
class InputLost:
    key: str
    generation: int


# meiva:note
# INPUT: the turn began because of inputs this session delivered, `keys` names them. HARNESS: the
# harness began it on its own (a revived queued message, a background-task wake-up, a timer).
class TurnOrigin(StrEnum):
    INPUT = "input"
    HARNESS = "harness"


# meiva:note
# Why the harness began a turn nobody here asked for. The CLI's own background tasks, timers and
# queued-message revival are first-class behaviour, so each such turn is observed in full and named
# by its cause, never dropped or folded into a neighbouring turn. UNKNOWN is for a turn the
# adapter can see but cannot explain.
# meiva:link base/lm/harness/docs/delivery.md
class HarnessCause(StrEnum):
    QUEUED_INPUT_REVIVED = "queued_input_revived"
    BACKGROUND_TASK = "background_task"
    SCHEDULED_WAKE = "scheduled_wake"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class TurnStarted:
    turn_id: str
    origin: TurnOrigin
    keys: tuple[str, ...]
    generation: int
    cause: HarnessCause | None = None
    detail: str | None = None
    record_start: int | None = None
    record_reply: int | None = None
    provider_turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class InterruptConfirmed:
    turn_id: str
    generation: int


UnsolicitedSink = Callable[[UnsolicitedOutput], None]


BridgeEvent = (
    SessionStarted
    | SessionBound
    | ContextCompacted
    | ContextUsage
    | ReasoningDelta
    | ReasoningText
    | TextDelta
    | TextBlockCompleted
    | AssistantText
    | ToolUse
    | ToolResult
    | RateLimitObserved
    | TurnCompleted
    | InputReceived
    | InputInContext
    | InputRejected
    | InputLost
    | TurnStarted
    | InterruptConfirmed
    | UnsolicitedOutput
    | SessionClosed
    | TurnFaulted
    | SessionFailed
    | SessionFaulted
)


# meiva:note
# `TextDelta` and `ReasoningDelta` alone are droppable: a consumer that falls behind
# may skip incremental stream deltas, but never a turn boundary, a tool result or a
# session binding, because losing one of those loses structure rather than detail.
# meiva:link base/lm/harness/docs/harness.md
def is_droppable(event: object) -> bool:
    return isinstance(event, (TextDelta, ReasoningDelta))
