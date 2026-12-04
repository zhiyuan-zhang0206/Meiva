"""SSE live projection — typed Redis pub/sub payloads for the real-time UI view.

These events are a **live projection**: they are published to the Redis
`meiva:events` channel and consumed by the frontend, and are never persisted.
They are distinct from the unified event-stream facts
(`base/telemetry/emitter.py` — `Event` LogRecord facts; Loki is the
only store and read side). A live projection is a render hint for
the UI; a telemetry event is a fact. The two never cross: nothing here is
written to the DB, and the telemetry emitter does not publish to this
channel.

Redis pub/sub channel + typed event payload.

SSE live-view event window — the single source of truth for how often the
frontend can render streaming events. The agent's event publisher coalesces
emitted deltas / exec chunks into this window (one event per window), and the
frontend throttles its stream re-parse to the same window, so producer and
consumer stay aligned at ~25 FPS. Regenerate the frontend copy via
`scripts/codegen/dump_frontend_constants.py` (pre-commit drift-checks it).


SDK (meiva/) and agent / UI (agent/, ui/) both publish / subscribe to
the same channel; this lives at the top level to avoid agent
triggering SDK init side effects via meiva import (same rationale as
exit_codes.py).

Design: one Pydantic `BaseModel` per role; the shared `role` field
uses `Literal[...]` as discriminator. `Event` is a discriminated
union; `EVENT_ADAPTER` is used in the UI tailer to
`validate_json(raw)` deserialize.

Wire format: `{"agent_id": int, "role": str, ...}`. `EVENT_ADAPTER`
raises `ValidationError` on unknown roles — adding a role requires
syncing producer and consumer; not forward-compat.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    model_serializer,
    model_validator,
)

from base.api_contracts.runtime_event import (
    AgentId,
    ConfirmedSeq,
    Epoch,
    OpaqueId,
    Seq,
    TimelineDraftKind,
    Timestamp,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

# One SSE event per window: the agent-side publisher coalesces deltas / chunks
# into this window and the frontend throttles stream parsing to the same value
# (see ui/web/src/lib/contracts/constants-generated.ts, generated from this constant).
EVENT_COALESCE_MS: int = 40


class _Base(BaseModel):
    """Shared field — role is overridden by subclasses with
    `Literal[...]` as the discriminator. `frozen=True` makes
    deserialized events immutable — consumers are read-only."""

    model_config = ConfigDict(frozen=True)

    agent_id: int


class ChatStart(_Base):
    """LLM started emitting text content (the model speaking to the
    user) — the UI starts a new chat block.

    `item_id` is the stable key coordinating the frontend timeline
    with the server snapshot; format `f"{msg_idx}.{block_idx}"`
    (msg_idx = AIMessage position in state.messages, block_idx =
    anthropic content_block_index). During streaming the frontend
    uses it to create items; after commit, the gateway timeline
    endpoint computes id by the same rule, matching ids on both
    sides = same logical item; on merge, the snapshot version wins,
    no more ts heuristic.
    """

    role: Literal["chat_start"] = "chat_start"
    item_id: str
    non_human_wake: bool = False
    explicit_visibility: bool = False
    delivery_mode: UserDeliveryMode | None = None
    source_message_id: str | None = None


class ChatDelta(_Base):
    """A small token slice of chat text — content is the delta text.
    See `item_id` in ChatStart.

    Persistence goes with the AIMessage into LangGraph
    state.messages (timeline endpoint refetch picks it up); real-time
    display relies on this event stream. The two paths are
    independent; the frontend can both stitch live and refetch the
    full content."""

    role: Literal["chat_delta"] = "chat_delta"
    item_id: str
    content: str
    non_human_wake: bool = False
    explicit_visibility: bool = False
    delivery_mode: UserDeliveryMode | None = None
    source_message_id: str | None = None


class CompactRequest(_Base):
    """Notification sent by the SDK right after the agent calls
    `meiva.self.compact(summary)` — the UI can display
    "compacting..."; content carries a human-readable description
    (length etc.)."""

    role: Literal["compact_request"] = "compact_request"
    content: str


class CompactDone(_Base):
    """Compact finished — signal that messages were modified in place
    on the **current agent**. The UI prints one line "compact done";
    does not switch agent (agent_id is unchanged)."""

    role: Literal["compact_done"] = "compact_done"


class CompactionMode(StrEnum):
    """The trigger of one externally visible compaction run."""

    AUTO = "auto"
    REQUEST = "request"


class CompactionStatus(StrEnum):
    """The terminal outcome of one externally visible compaction run."""

    SUCCESS = "success"
    FAILURE = "failure"
    REPLACED = "replaced"


class CompactStarted(_Base):
    """A forced/auto compaction began — the compaction LLM is running and
    the history has not been replaced yet; the UI renders a ticking
    "Compacting" block until the matching `CompactFinished` (same
    `compact_id`) arrives.

    `started_at` is the server-side ISO-8601 UTC start time — the countdown
    basis (transport arrival can lag a degraded link). `mode` names the
    trigger class: `request` = an explicitly enqueued compact_request (the
    UI/API Compact action), `auto` = framework-initiated without a request
    (the before_llm context threshold hook).
    The agent-authored `meiva.self.compact` path is not a forced compaction —
    it keeps emitting `CompactRequest` / `CompactDone` only, without a
    ticking block."""

    role: Literal["compact_started"] = "compact_started"
    compact_id: str
    started_at: str
    mode: CompactionMode


class CompactFinished(_Base):
    """Terminal signal for one compaction run (`compact_id`) — emitted
    exactly once per `CompactStarted`, on every path.

    `status`:
    - `success` — a summary was generated and applied; `CompactDone` is
      emitted at the same point and keeps its meaning (messages modified in
      place; UI re-fetch), so this event only closes the ticking block;
    - `failure` — every attempt failed (`CompactionFailedError`); the
      conversation is preserved and the turn aborts;
    - `replaced` — the run's outcome was discarded without being applied:
      superseded by a later compaction in the same claim batch, or dropped
      by a co-batched cancel.
    """

    role: Literal["compact_finished"] = "compact_finished"
    compact_id: str
    status: CompactionStatus
    finished_at: str


class CodeStart(_Base):
    """LLM started emitting agent code — the UI starts a new code
    block. See `item_id` in ChatStart."""

    role: Literal["code_start"] = "code_start"
    item_id: str


class CodeDelta(_Base):
    """A small token slice within a code block — content is the
    delta text."""

    role: Literal["code_delta"] = "code_delta"
    item_id: str
    content: str


class ReasoningStart(_Base):
    """LLM started emitting thinking content (internal reasoning) —
    the UI starts a new reasoning block. See `item_id` in ChatStart."""

    role: Literal["reasoning_start"] = "reasoning_start"
    item_id: str


class ReasoningDelta(_Base):
    """A small token slice of thinking content — content is the
    delta text."""

    role: Literal["reasoning_delta"] = "reasoning_delta"
    item_id: str
    content: str


def _omit_missing(value: object) -> bool:
    return value is None


class ExecStart(_Base):
    """Code stream finished, subprocess began executing — the UI
    displays an empty code-output block that will fill with streaming
    output. `item_id` is the stable key matching the subsequent
    ExecOutputChunk / ExecOutput events so the placeholder is reused."""

    role: Literal["exec_start"] = "exec_start"
    item_id: str
    call_item_id: str | None = Field(default=None, exclude_if=_omit_missing)


class ExecOutputChunk(_Base):
    """Incremental subprocess stdout/stderr fragments pushed as the
    subprocess runs — the UI streams append-display without waiting
    for the entire exec to finish.

    Shares `item_id` with ExecOutput (the final
    wrap_code_output-enveloped full version); the frontend finds the
    code_output item by id and appends the delta. On exec completion
    ExecOutput upserts the same id and replaces it with the
    commit-version with envelope header.

    A keepalive frame has no content and is emitted at ~2Hz while the
    subprocess runs without producing output, so the frontend can show the
    exec is alive without appending text.

    `content` is text already incrementally UTF-8 decoded (subprocess
    output is bytes, multi-byte characters may cross chunk
    boundaries; `codecs.IncrementalDecoder` buffers at boundaries)."""

    role: Literal["exec_output_chunk"] = "exec_output_chunk"
    item_id: str
    content: str
    keepalive: bool = False


class ExecOutput(_Base):
    """Final exec stdout/stderr/exit code — the same blob the kernel feeds
    back to the agent and the UI displays. One shared view by design; the
    full unfiltered traceback goes to the logs for debugging.

    `item_id` format `f"{msg_idx}.0"`, msg_idx = position of
    ToolMessage(exec_output) in state.messages (exec_node returns
    Command and LangGraph appends). Matches the id the gateway
    timeline endpoint computes for the same ToolMessage; also shared
    with ExecOutputChunk (streaming fragments)."""

    role: Literal["exec_output"] = "exec_output"
    item_id: str
    content: str
    call_item_id: str | None = Field(default=None, exclude_if=_omit_missing)


class Error(_Base):
    """User-perceivable failure (graph.ainvoke raised, Compaction
    LLM failed, chat persistence FK collision etc.). The UI should
    show content and reset streaming state. A permanent provider rejection
    additionally carries the classifier fields and an explicit recovery action,
    so an idling blocked agent is not presented as ordinarily runnable."""

    role: Literal["error"] = "error"
    content: str
    error_class: str | None = None
    provider: str | None = None
    status: int | None = None
    reason: str | None = None
    blocked: bool = False
    recovery: str | None = None


class Cancelled(_Base):
    """User actively clicked Stop (Web UI button) or the kernel
    received a cancel signal and terminated the current turn. The UI
    resets streaming state and prints an "Aborted" line.

    Distinct from `Error`: Error is an exception failure; Cancelled
    is explicit user intent."""

    role: Literal["cancelled"] = "cancelled"


class InboundArrived(_Base):
    """New system event: any inbound message INSERTed into
    inbound_messages publishes this. The Developer view uses it to
    show external inbound arrivals in real time."""

    role: Literal["inbound_arrived"] = "inbound_arrived"
    inbound_id: int
    kind: str
    source: str
    content: str


class TokenUsage(_Base):
    """Published on LLM call completion — `input_tokens` is the
    context window the model actually saw (system prompt + all
    messages history), i.e. "how much of the context window was used".

    chunk-level input_tokens is unavailable (both Anthropic and
    OpenAI return usage_metadata only once at the end of the stream),
    so this event fires once per LLM call. The UI shows
    input_tokens as an absolute number. output_tokens is carried but
    not displayed. reasoning_tokens is the reasoning portion of
    output — present for all providers: Anthropic (via
    ThinkingTokensChatAnthropic surfacing thinking_tokens), Gemini,
    OpenAI, and DeepSeek (via anthropic-compatible endpoint); defaults
    to 0 when absent."""

    role: Literal["token_usage"] = "token_usage"
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0


# meiva:note
# Empty, live-view-only model liveness, including requests with no visible reasoning summary.
# msg_idx locates an ephemeral waiting card; no content, token or reasoning timing is inferred.
class LLMKeepalive(_Base):
    role: Literal["llm_keepalive"] = "llm_keepalive"
    msg_idx: int = Field(ge=0)
    content: Literal[""] = ""


class LLMDone(_Base):
    """LLM streaming completed — published by
    `RedisStreamHandler.finish()`.

    UI uses it to trigger timeline reload: if the user refreshes /
    switches agents while the agent is streaming, missing *_start
    events leaves accumulated partial items (the frontend marks
    partial and renders ellipsis + italic). When the stream
    completes, LangGraph state.messages has the commit-version
    AIMessage; the frontend receives LLMDone and triggers reload to
    fetch the full timeline overwriting partials.
    """

    role: Literal["llm_done"] = "llm_done"


def _omit_unclaimed(claimed: object) -> bool:
    return not claimed


class TimelineSnapshot(_Base):
    """Timeline snapshot, published by the agent at each graph node
    **enter** (`agent.graph.node_log.node_lifecycle`), rendered from the
    node's in-memory state.messages. The gateway forwards it unchanged; the
    frontend merges it via mergeSnapshotWithStreaming.

    Snapshots are INCREMENTAL: `items` carries only the messages committed
    since the agent's last published snapshot (a per-process cursor), so the
    render cost is O(new commits) and the per-enter anchors DB query is gone.
    Full-window snapshots (the tail window of the whole history) are
    published on the first enter after process start, after a compaction
    shrink, and as the claim node's turn-end fallback. The frontend does not
    need to tell the two shapes apart on the wire: both merge by item_id
    (snapshot ids replace prev; everything else in prev is kept).

    No system-prompt special-casing: full-window snapshots carry the ~128KB
    item (0.0) when the tail window contains it (guaranteed at spawn — the
    history is short); incremental snapshots never contain it (message 0 is
    below the cursor). The frontend's id-replace merge keeps a single copy
    either way; the cold-load GET /timeline endpoint re-attaches 0.0 for
    long conversations where tail-windowing drops it.

    Rendering from in-memory state (not a checkpoint re-read) is what makes
    this race-free: LangGraph commits checkpoints asynchronously, so a re-read
    can miss the just-claimed inbound, whereas in-memory state.messages
    reflects the reducer the instant it applies.

    `msg_count` = `len(state.messages)` at publish time — ALWAYS the full
    length, never the window/incremental length (hard invariant). The
    frontend distinguishes future / committed for partial items
    `item_id = "{msg_idx}.{block_idx}"`:
    - partial.msg_idx == msg_count -> single future position
      (LLM/exec is streaming the next message), keep;
    - other partials not in the snapshot -> stale (old high msg_idx after
      compact / error-interrupted generation), drop — the frontend's narrow
      partial-cleaning rule.
    """

    role: Literal["timeline_snapshot"] = "timeline_snapshot"
    items: list[dict[str, object]]  # list of TimelineItem.model_dump()
    msg_count: int
    claimed_inputs: bool = Field(default=False, exclude_if=_omit_unclaimed)
    retires: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_empty_retires(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        data = object_of(handler, self)
        if not is_object_dict(data):
            raise TypeError("a model serializer returned a non-object")
        if not self.retires:
            del data["retires"]
        return data


class TimelineHead(_Base):
    role: Literal["timeline_head"] = "timeline_head"
    agent_id: AgentId
    head_seq: Seq
    freshness: Literal["fresh", "stale"]


class TimelineDraft(_Base):
    role: Literal["timeline_draft"] = "timeline_draft"
    agent_id: AgentId
    epoch: Epoch
    context_id: OpaqueId
    turn_id: OpaqueId
    block_id: OpaqueId | None
    kind: TimelineDraftKind = "reply"
    delta_seq: ConfirmedSeq
    op: Literal["append", "clear", "replace"]
    text: Annotated[str, Field(max_length=16384)]
    started_at: Timestamp
    ended_at: Timestamp | None = None
    done: bool | None = None
    source: str | None = None
    inbound_id: int | None = None
    is_error: bool | None = None

    @model_validator(mode="after")
    def _validate_times(self) -> Self:
        if self.done is True and self.ended_at is None:
            raise ValueError("A completed timeline draft must carry ended_at")
        if self.ended_at is not None and self.ended_at < self.started_at:
            raise ValueError("Timeline draft ended_at must not precede started_at")
        return self


TimelineSignal = TimelineHead | TimelineDraft


class InboundCommitted(_Base):
    """The claim node envelope-wrapped a chat inbound into a
    HumanMessage and wrote into LangGraph state.messages; publishes
    a protocol-layer ACK.

    Distinct from `InboundArrived`:
    - InboundArrived: gateway publishes on INSERT completion (the
      message is enqueued; the agent has not yet seen it). The
      frontend uses this as a client-side echo so the user sees
      their message immediately.
    - InboundCommitted: claim node publishes after processing (the
      message is in state.messages; GET /timeline can fetch the
      commit version). The frontend uses this as a reload trigger.

    Both are needed: without InboundArrived, the user feels no
    response after sending; without InboundCommitted, the frontend
    does not know when GET /timeline can fetch the envelope-wrapped
    version.
    """

    role: Literal["inbound_committed"] = "inbound_committed"
    inbound_id: int


class ToUserChanged(_Base):
    """The home-machine file changed; readers fetch its authoritative contents."""

    role: Literal["to_user_changed"] = "to_user_changed"


class OngoingChanged(_Base):
    role: Literal["ongoing_changed"] = "ongoing_changed"


class WorkspacePanelsResync(_Base):
    agent_id: int = Field(default=0, ge=0, le=0)
    role: Literal["workspace_panels_resync"] = "workspace_panels_resync"


class AgentSpawned(_Base):
    """A committed agent creation invalidates the live roster.

    Consumers read authoritative cards and ancestry; the event carries no
    state that could overwrite a newer snapshot.
    """

    role: Literal["agent_spawned"] = "agent_spawned"


class AgentUpdated(_Base):
    """A committed lifecycle or display-state change invalidates agent reads.

    This hint identifies the changed agent; consumers reconcile from their
    authoritative read surface rather than applying an unversioned snapshot.
    """

    role: Literal["agent_updated"] = "agent_updated"


class LabelUpdated(_Base):
    """Thread label change notification:
    - gateway BackgroundTask LLM finished generating + CAS write
      succeeded publishes
    - PATCH /api/agents/{id} user manual edit / reset publishes
      after write

    `label=None` means reset back to "not set" (frontend fallback
    `#N`).
    """

    role: Literal["label_updated"] = "label_updated"
    label: str | None


# meiva:note
# Published when the agent asks a question via `meiva.ui.ask`. Carries only the lightweight header
# (not the body), so the open-question list refetches. A question also
# publishes AgentUpdated, which invalidates the selected agent's authoritative detail read for
# inspector consumers.
class QuestionAsked(_Base):
    role: Literal["question_asked"] = "question_asked"
    question_id: int
    title: str


# meiva:note
# Published when an open question leaves the queue; the frontend refetches the open questions.
# The resolution's write or delivery path also publishes AgentUpdated, keeping the inspector
# snapshot independent of this event.
class QuestionResolved(_Base):
    role: Literal["question_resolved"] = "question_resolved"
    question_id: int


# meiva:note
# Published when the notification spine stages one push; every transport renders from this role
# instead of deriving its own trigger from agent state. The payload is the row just written to
# `notification_events`: `tag` names the one on-screen notification it concerns and `action` says
# whether to raise it, silently replace its content or take it away. A reconnecting client
# deduplicates on `notification_id`.
# meiva:link base/events/notifications/README.md
class NotificationEmitted(_Base):
    role: Literal["notification"] = "notification"
    notification_id: int
    category: str
    action: Literal["alert", "replace", "retract"]
    tag: str
    subject: str
    body: str | None = None
    href: str | None = None
    importance: str


Event = Annotated[
    ChatStart
    | ChatDelta
    | CompactRequest
    | CompactDone
    | CompactStarted
    | CompactFinished
    | CodeStart
    | CodeDelta
    | ReasoningStart
    | ReasoningDelta
    | ExecStart
    | ExecOutputChunk
    | ExecOutput
    | Error
    | Cancelled
    | InboundArrived
    | InboundCommitted
    | LabelUpdated
    | ToUserChanged
    | OngoingChanged
    | WorkspacePanelsResync
    | TokenUsage
    | LLMKeepalive
    | LLMDone
    | TimelineSnapshot
    | TimelineHead
    | TimelineDraft
    | AgentSpawned
    | AgentUpdated
    | QuestionAsked
    | QuestionResolved
    | NotificationEmitted,
    Field(discriminator="role"),
]

# One registry listing every live role with its fleet-wide flag (R2-C):
# SYSTEM_ROLES / GLOBAL_ROLES and the runtime EVENT_ADAPTER derive from it, so
# adding a role means adding the class + one entry here (and the static `Event`
# union below — a bidirectional test in base/events/live/tests/test_events_wire_format.py
# pins union == registry).
ROLE_CLASSES: tuple[tuple[type[Event], bool], ...] = (
    (ChatStart, False),
    (ChatDelta, False),
    (CompactRequest, False),
    (CompactDone, False),
    (CompactStarted, False),
    (CompactFinished, False),
    (CodeStart, False),
    (CodeDelta, False),
    (ReasoningStart, False),
    (ReasoningDelta, False),
    (ExecStart, False),
    (ExecOutputChunk, False),
    (ExecOutput, False),
    (Error, False),
    (Cancelled, False),
    (InboundArrived, False),
    (InboundCommitted, False),
    (LabelUpdated, True),
    (ToUserChanged, True),
    (OngoingChanged, True),
    (WorkspacePanelsResync, True),
    (TokenUsage, False),
    (LLMKeepalive, False),
    (LLMDone, False),
    (TimelineSnapshot, False),
    (TimelineHead, False),
    (TimelineDraft, False),
    (AgentSpawned, True),
    (AgentUpdated, True),
    (QuestionAsked, True),
    (QuestionResolved, True),
    (NotificationEmitted, True),
)


# TypeAdapter is faster than calling `ChatDelta.model_validate_json(...)`
# each time; one global instance is reused. Unknown roles raise
# `pydantic.ValidationError`. Derived from the registry so a new role is
# validated on the wire without a second hand-written list.
EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(
    Annotated[
        Union[tuple(cls for cls, _ in ROLE_CLASSES)],  # noqa: UP007 — runtime union construction, not an annotation
        Field(discriminator="role"),
    ]
)


# meiva:note
# The `role` literal an event class declares, read from its field default: pydantic types `default` as
# `Any`, and an event class whose `role` is not a string is a declaration bug that stops the import.
def _role_of(cls: type[Event]) -> str:
    default = object_of(getattr, cls.model_fields["role"], "default")
    if not isinstance(default, str):
        raise TypeError(
            f"{cls.__name__}.role must default to a string, got {type(default).__name__}"
        )
    return default


# All events publish to settings.data_plane.events_channel (default 'meiva:events');
# the UI subscribes to that one channel to receive every role. Derived from the
# registry — each class's `role` literal is the single declaration.
SYSTEM_ROLES: frozenset[str] = frozenset(_role_of(cls) for cls, _ in ROLE_CLASSES)

# meiva:note
# Cross-agent, low-frequency subset forwarded on the global /api/system
# broadcast — every connected client sees these for *all* agents. Only the
# fleet-wide views consume them: the sidebar agent list (spawned / updated /
# label), the question feed (question
# asked / resolved), and cluster-update takeover. The high-frequency
# per-turn roles (chat_delta / code_delta / reasoning_delta /
# exec_output_chunk / timeline_snapshot / token_usage / ...) are deliberately
# excluded — they go only to the per-agent /api/agents/{id}/system stream of
# the agent currently being observed, so N open clients x M running agents do
# not fan every token slice out N*M-fold. GLOBAL_ROLES is a strict subset of
# SYSTEM_ROLES; the per-agent endpoint still forwards the full SYSTEM_ROLES
# (filtered by agent_id). The `True` flags in _ROLE_CLASSES are the derivation.
GLOBAL_ROLES: frozenset[str] = frozenset(_role_of(cls) for cls, g in ROLE_CLASSES if g)
