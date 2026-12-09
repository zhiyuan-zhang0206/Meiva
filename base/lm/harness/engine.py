from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from base.api_contracts.agent_contract import ResumeState, SubmissionBatch
from base.lm.harness.delivery import HarnessInput, InputPreparation, Reconciliation
from base.lm.harness.events import BridgeEvent, TurnCompleted, Usage


# meiva:note
# What one harness turn produced, in the terms the graph already accounts for: the
# reply text, the provider usage the turn reported, and the turn boundary that
# closed it. It is built from the turn's `TurnCompleted` and the text streamed during it.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True, slots=True)
class HarnessTurn:
    turn_id: str
    text: str
    usage: Usage
    cost_usd: float | None
    subtype: str
    is_error: bool
    interrupted: bool
    stop_reason: str | None = None
    num_turns: int = 1
    steps: tuple[Usage, ...] = ()
    # meiva:note
    # What the provider said went wrong, when it said more than a subtype. `api_error_status` is the
    # HTTP status of a failed API call the result reports as `is_error` with `subtype="success"`
    # (the SDK documents that shape), and `errors` is what the CLI declares about the failure: its
    # own list, or the provider's sentence a failed API call carries in `result`. Both are read only
    # to build a fault message, and `errors` is that message's only source of detail; a turn that
    # succeeded carries neither.
    api_error_status: int | None = None
    errors: tuple[str, ...] = ()
    error_code: str | None = None
    usage_uncertain: bool = False
    session_id: str | None = None
    generation: int = 0


def completed_turn(event: TurnCompleted, streamed: str) -> HarnessTurn:
    return HarnessTurn(
        turn_id=event.turn_id,
        text=event.text or streamed,
        usage=event.usage,
        cost_usd=event.cost_usd,
        subtype=event.subtype,
        is_error=event.is_error,
        interrupted=event.interrupted,
        stop_reason=event.stop_reason,
        num_turns=max(event.num_turns, 1),
        steps=event.steps,
        api_error_status=event.api_error_status,
        errors=event.errors,
        error_code=event.error_code,
        usage_uncertain=event.usage_uncertain,
        session_id=event.session_id,
        generation=event.generation,
    )


# meiva:note
# The adapter contract the bridge consumes, stated structurally: the three
# adapters share these member shapes without sharing a base class, and a test fake
# needs only to look like one. `deliver` hands inputs to the foreground and returns when they
# are handed over; everything that happens to them comes back on `events()`.
# meiva:link base/lm/harness/docs/harness.md
class HarnessSession(Protocol):
    def start(self, *, resume: str | None = None) -> Awaitable[None]: ...
    def deliver(self, inputs: Sequence[HarnessInput]) -> Awaitable[None]: ...
    def reconcile(self, keys: Sequence[str]) -> Awaitable[Mapping[str, Reconciliation]]: ...
    def adopt(self, keys: Sequence[str]) -> None: ...
    def events(self) -> AsyncIterator[BridgeEvent]: ...
    def interrupt(self, *, turn_id: str | None = None) -> Awaitable[object]: ...
    def close(self, *, reason: str = "closed") -> Awaitable[None]: ...

    @property
    def session_id(self) -> str | None: ...

    @property
    def generation(self) -> int: ...

    # meiva:note
    # The three states are the whole contract: None while the CLI child is still
    # running or was never observable, 0 when it exited normally, non-zero when it
    # exited abnormally. A session that has no child of its own (none today, but the
    # built-in loop is not a session) must answer None rather than invent a 0 — a
    # faked 0 is indistinguishable from a clean exit forever after.
    @property
    def exit_code(self) -> int | None: ...


@dataclass(frozen=True, slots=True)
class CredentialAuthority:
    revision: Callable[[], Awaitable[str | None]]
    verify: Callable[[str | None], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class CloseEvidence:
    session_id: str | None
    generation: int
    isolated: bool | None
    exit_code: int | None
    residue: tuple[tuple[int, float | None], ...] = ()


@runtime_checkable
class LatestTurnReporting(Protocol):
    @property
    def latest_turn_id(self) -> str | None: ...


@runtime_checkable
class CloseIsolationReporting(Protocol):
    @property
    def close_isolated(self) -> bool | None: ...


@runtime_checkable
class CliProcessReporting(Protocol):
    @property
    def cli_pid(self) -> int | None: ...


@runtime_checkable
class DeferredInputDelivery(Protocol):
    def deliver_with_opening(
        self, inputs: Sequence[HarnessInput], prepare: InputPreparation
    ) -> Awaitable[None]: ...


# meiva:note
# Who keeps a conversation's `context_digests` (see `SessionRecord`). The check is structural, like
# the background-work reporting: a session that cannot keep them is still a valid session, and the
# bridge then hands it no refreshed context at all rather than the full text on every turn.
# meiva:link base/lm/harness/docs/harness.md
@runtime_checkable
class ContextDigestKeeping(Protocol):
    @property
    def context_digests(self) -> Mapping[str, str]: ...

    def record_context_digests(self, digests: Mapping[str, str]) -> None: ...


# meiva:note
# Structural silence/background-wait contracts on `HarnessSession`:
# - `SilenceFloorReporting` returns the monotonic floor covering declared in-turn silent waits (e.g.
#   Antigravity one-shot `schedule(DurationSeconds=...)` timers before a reply).
# - `ForegroundIdleReporting` confirms that live open turns have no active foreground planner.
#   Claude Code and Codex close their turns with `TurnCompleted` and do not report open-turn idleness.
# - `BackgroundWaitReporting` confirms actual parked work for EOF settlement.
# meiva:link agent/graph/docs/harness-foreground.md
@runtime_checkable
class SilenceFloorReporting(Protocol):
    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None: ...


@runtime_checkable
class ForegroundIdleReporting(Protocol):
    def foreground_idle(self, turn_ids: Collection[str]) -> Awaitable[bool]: ...


@dataclass(frozen=True, slots=True)
class ForegroundStallProof:
    session_id: str
    generation: int
    turn_id: str
    accepted_input_watermark: int
    observed_monotonic: float
    expires_monotonic: float


@runtime_checkable
class ForegroundStallReporting(Protocol):
    @property
    def session_id(self) -> str | None: ...

    @property
    def generation(self) -> int: ...

    def foreground_stall_proof(
        self, turn_ids: Collection[str], *, accepted_input_watermark: int
    ) -> Awaitable[ForegroundStallProof | None]: ...


@runtime_checkable
class BackgroundWaitReporting(Protocol):
    def waiting_on_background(self, turn_ids: Collection[str]) -> Awaitable[bool]: ...


# meiva:note
# Adapters whose native reasoning timing is collected out-of-band (for example, Antigravity's
# `GetCascadeTrajectory` sidecar) expose a non-blocking refresh trigger so the live timeline sink
# can ask for fresh timing facts when new planner rows land on disk while stdout is silent.
# Checked structurally so adapters without sidecar timing need no boilerplate.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
@runtime_checkable
class TimingRefreshing(Protocol):
    def request_timing_refresh(self) -> None: ...


# meiva:note
# What the graph reads of a subscription: the next event, or None once the stream has ended, and a way
# to stop watching. `pump.Subscription` is the implementation.
# meiva:link base/lm/harness/docs/delivery.md
class EventSubscription(Protocol):
    @property
    def unread(self) -> bool: ...

    def get(self) -> Awaitable[BridgeEvent | None]: ...
    def close(self) -> None: ...


# meiva:note
# What a graph run needs from a live external session: watch its events, hand it inputs, interrupt the
# foreground, retire or close the session. The graph never reaches into an adapter, and it never asks
# "did that input arrive": every outcome of an input comes back as an event on a subscription, so a
# caller subscribes first and delivers second. `notify_inbound` / `wait_inbound` carry the host's
# "new inbound for this agent" wake to a graph invocation that is already running.
# meiva:link base/lm/harness/docs/delivery.md
class TurnEngine(Protocol):
    @property
    def model(self) -> str | None: ...

    @property
    def generation(self) -> int: ...

    @property
    def has_unpresented_turn(self) -> bool: ...

    def subscribe(self) -> Awaitable[EventSubscription]: ...
    @property
    def context_compacted(self) -> bool: ...

    def deliver(
        self, inputs: Sequence[HarnessInput], *, compaction_note: str = ""
    ) -> Awaitable[None]: ...
    def reconcile(self, keys: Sequence[str]) -> Awaitable[Mapping[str, Reconciliation]]: ...
    def adopt(self, keys: Sequence[str]) -> None: ...
    def interrupt(self) -> Awaitable[object]: ...
    def retire(self, reason: str) -> Awaitable[None]: ...
    def close(self, *, reason: str = "closed") -> Awaitable[None]: ...
    def notify_inbound(self) -> None: ...
    def wait_inbound(self, timeout: float) -> Awaitable[None]: ...
    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None: ...

    # meiva:note
    # The same three states as the adapter's `exit_code`, asked of the engine the
    # graph holds: it is what a retiring host records on the agent row. Read it
    # AFTER `close()` — before that the child may still be running, and the answer
    # would be a stale None rather than the truth.
    @property
    def exit_code(self) -> int | None: ...


@runtime_checkable
class RuntimeSession(TurnEngine, Protocol):
    def updates(self, state: ResumeState) -> Awaitable[EventSubscription]: ...
    def submit(
        self, batch: SubmissionBatch[HarnessInput], *, compaction_note: str = ""
    ) -> Awaitable[None]: ...
