# meiva:note
# The foreground's bookkeeping as a pure value: what was handed over and what became of it. An input
# handed to an external harness is settled by exactly one fact: it entered the model's context (ACK 2),
# the harness refused it, or the harness declared it lost. A turn ending settles nothing. This module
# folds the harness's events into those facts and says when the graph invocation may end; it does no
# I/O, so every rule is exercised with plain events.
# meiva:link agent/graph/docs/harness-turn.md

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType

from agent.runtime.external.harness_render import fit_input_images, skipped_images_note
from base.agents.messages.harness_input_key import row_input_key
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.reply_intent import parse_reply_visibility
from base.lm.harness import (
    AssistantText,
    BridgeEvent,
    ContextCompacted,
    HarnessInput,
    HarnessTurnStalledError,
    ImageBlock,
    InputBlock,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    InterruptConfirmed,
    ReasoningDelta,
    ReasoningText,
    Reconciliation,
    SessionFailed,
    StreamEnd,
    TextBlock,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.engine import HarnessTurn
from base.native_process.runtime_incarnation import ClaimAttempt, RowDisposition

__all__ = [
    "RESUME_AFTER_RESTART",
    "Commit",
    "Foreground",
    "HaltedInputs",
    "HaltedSettlement",
    "Handed",
    "Reconciled",
    "Requeue",
    "Retain",
    "Settlement",
    "TurnProtocol",
    "event_generation",
    "group_handed_rows",
    "partition_halted_inputs",
    "plan_reconciliation",
    "pop_committed_for_halt",
    "split_reconciled_for_halt",
]


# meiva:note
# One input handed to the harness and not yet settled. `inbound_id` names its inbox row; a synthetic
# input (a continuation note, a fork marker, a visibility correction) has no row and `None` there.
# One wake's batch is one input: `inbound_id` is the row that names it (the first that is not passive)
# and `carried` the other rows that ride in its text, settled with it by the one acknowledgement.
# meiva:link agent/graph/docs/harness-turn.md
@dataclass(frozen=True, slots=True)
class Handed:
    key: str
    inbound_id: int | None
    human: bool = False
    carried: tuple[int, ...] = ()
    attempts: tuple[ClaimAttempt, ...] = ()

    @classmethod
    def from_claim(cls, row: ClaimedInbound, *, human: bool = False) -> Handed:
        attempts = (
            (ClaimAttempt(row_id=row.id, claimed_at=row.claimed_at),)
            if row.claimed_at is not None
            else ()
        )
        return cls(row_input_key(row.id, row.payload), row.id, human=human, attempts=attempts)

    @property
    def row_ids(self) -> tuple[int, ...]:
        return (*(() if self.inbound_id is None else (self.inbound_id,)), *self.carried)


# meiva:note
# The rows of one wake's batch as one input: the first row that is not passive names it (a batch of
# passive rows alone is never handed over), the others ride in its text and settle with it.
def merge_handed(parts: Sequence[tuple[Handed, bool]]) -> Handed:
    primary = next((h for h, passive in parts if not passive), parts[0][0])
    return Handed(
        primary.key,
        primary.inbound_id,
        any(h.human for h, _ in parts),
        tuple(i for h, _ in parts for i in h.row_ids if i != primary.inbound_id),
        tuple(attempt for h, _ in parts for attempt in h.attempts),
    )


@dataclass(frozen=True, slots=True)
class Commit:
    handed: Handed
    turn_id: str


@dataclass(frozen=True, slots=True)
class Requeue:
    handed: Handed
    reason: str


@dataclass(frozen=True, slots=True)
class Retain:
    handed: Handed


Settlement = Commit | Requeue | Retain


# meiva:link agent/graph/docs/harness-foreground.md
def _input_disposition(
    evidence: InputInContext | InputLost | InputRejected | Reconciliation, *, direct: bool
) -> RowDisposition | None:
    match evidence:
        case InputInContext() | Reconciliation.IN_CONTEXT:
            return RowDisposition.CONSUME
        case InputRejected():
            return RowDisposition.DEFER
        case InputLost() | Reconciliation.NOT_FOUND if not direct:
            return RowDisposition.DEFER
        case InputLost() | Reconciliation.NOT_FOUND | Reconciliation.UNKNOWN:
            return RowDisposition.UNKNOWN
        case Reconciliation.PERSISTED_UNDELIVERED:
            return None


# meiva:note
# `handed` keeps delivery order. `turns` are the turns the harness is running, whoever began them.
# Both `awaiting_reply_turns` and `replied_turns` are strict subsets of `turns`:
# - `TurnStarted` and a settled `InputInContext` (when its turn is open) add `turn_id` to
#   `awaiting_reply_turns` and remove it from `replied_turns`;
# - top-level foreground activity (`ToolUse`/`ToolResult` without `parent_tool_use_id`, `TextDelta`,
#   `ReasoningDelta`, `ReasoningText`) re-arms `awaiting_reply_turns` so multi-step turns that emit
#   commentary before tools never lose the stall watchdog;
# - a non-empty `AssistantText` clears `awaiting_reply_turns` and marks `replied_turns` only when
#   `turn_id` is open, no `handed` input is in flight and the caller proved this reply covers
#   the turn's latest accepted input;
# - `can_wait_on_background` records reply settlement. The stall and EOF paths use it together
#   with their respective live adapter evidence.
@dataclass(frozen=True, slots=True)
class Foreground:
    handed: tuple[Handed, ...] = ()
    turns: frozenset[str] = frozenset()
    generation: int = 0
    awaiting_reply_turns: frozenset[str] = frozenset()
    replied_turns: frozenset[str] = frozenset()

    @property
    def quiet(self) -> bool:
        return not self.handed and not self.turns

    @property
    def awaiting_reply(self) -> bool:
        return bool(self.handed or self.awaiting_reply_turns)

    @property
    def can_wait_on_background(self) -> bool:
        return (
            bool(self.turns)
            and not self.handed
            and not self.awaiting_reply_turns
            and self.turns <= self.replied_turns
        )

    def bound_stall_wait(self, *, timeout: float, silent: float, stall_seconds: float) -> float:
        if silent >= stall_seconds:
            raise HarnessTurnStalledError(
                f"no event from the harness for {silent:.0f}s (threshold "
                f"{stall_seconds:g}s) with {len(self.handed)} input(s) unsettled "
                f"and {len(self.turns)} turn(s) open",
                silent_seconds=silent,
                stall_seconds=stall_seconds,
            )
        return min(timeout, stall_seconds - silent)

    def hand(self, batch: tuple[Handed, ...]) -> Foreground:
        return replace(self, handed=(*self.handed, *batch))

    # meiva:link agent/graph/docs/harness-foreground.md
    def is_stale(
        self, event: BridgeEvent, *, live_generation: int | None = None, direct: bool = False
    ) -> bool:
        generation = event_generation(event)
        if generation is None:
            return False
        if 0 < generation < self.generation:
            return True
        if live_generation is None:
            return False
        if direct and isinstance(event, (InputInContext, InputRejected, InputLost)):
            return generation != live_generation
        return isinstance(event, SessionFailed) and generation > 0 and generation != live_generation

    # meiva:note
    # Inputs that were certainly never handed over (the session could not take them) leave the unsettled
    # set without a settlement: there is nothing to write for them.
    def withdraw(self, keys: frozenset[str]) -> Foreground:
        return replace(self, handed=tuple(h for h in self.handed if h.key not in keys))

    def on_event(
        self, event: BridgeEvent, *, reply_current: bool = True, direct: bool = False
    ) -> tuple[Foreground, tuple[Settlement, ...]]:
        if self.is_stale(event):
            return self, ()
        match event:
            case TurnStarted(turn_id=turn_id):
                return replace(
                    self,
                    turns=self.turns | {turn_id},
                    awaiting_reply_turns=self.awaiting_reply_turns | {turn_id},
                    replied_turns=self.replied_turns - {turn_id},
                ), ()
            case TurnCompleted(turn_id=turn_id):
                return replace(
                    self,
                    turns=self.turns - {turn_id},
                    awaiting_reply_turns=self.awaiting_reply_turns - {turn_id},
                    replied_turns=self.replied_turns - {turn_id},
                ), ()
            case InputInContext() | InputRejected() | InputLost():
                return self._observe_input(event, direct=direct)
            case (
                ToolUse(turn_id=turn_id, parent_tool_use_id=None)
                | ToolResult(turn_id=turn_id, parent_tool_use_id=None)
                | TextDelta(turn_id=turn_id)
                | ReasoningDelta(turn_id=turn_id)
                | ReasoningText(turn_id=turn_id)
            ):
                return self._rearm(turn_id), ()
            case AssistantText(turn_id=turn_id, text=text) if text.strip() and reply_current:
                return self._mark_replied(turn_id), ()
            case _:
                return self, ()

    def _observe_input(
        self, event: InputInContext | InputRejected | InputLost, *, direct: bool
    ) -> tuple[Foreground, tuple[Settlement, ...]]:
        disposition = _input_disposition(event, direct=direct)
        if disposition is RowDisposition.CONSUME and isinstance(event, InputInContext):
            turn_id = event.turn_id
            updated, settlements = self._settle(event.key, lambda handed: Commit(handed, turn_id))
            return (updated._on_committed(turn_id) if settlements else updated), settlements
        if disposition is RowDisposition.DEFER:
            reason = (
                event.reason if isinstance(event, InputRejected) else "the harness lost the input"
            )
            return self._settle(event.key, lambda handed: Requeue(handed, reason))
        return self._settle(event.key, Retain)

    def _on_committed(self, turn_id: str) -> Foreground:
        if turn_id not in self.turns:
            return self
        return replace(
            self,
            awaiting_reply_turns=self.awaiting_reply_turns | {turn_id},
            replied_turns=self.replied_turns - {turn_id},
        )

    def _rearm(self, turn_id: str) -> Foreground:
        if turn_id not in self.turns or (
            turn_id in self.awaiting_reply_turns and turn_id not in self.replied_turns
        ):
            return self
        return replace(
            self,
            awaiting_reply_turns=self.awaiting_reply_turns | {turn_id},
            replied_turns=self.replied_turns - {turn_id},
        )

    def _mark_replied(self, turn_id: str) -> Foreground:
        if turn_id not in self.turns or self.handed:
            return self
        return replace(
            self,
            awaiting_reply_turns=self.awaiting_reply_turns - {turn_id},
            replied_turns=self.replied_turns | {turn_id},
        )

    def _settle(
        self, key: str, make: Callable[[Handed], Settlement]
    ) -> tuple[Foreground, tuple[Settlement, ...]]:
        found = next((h for h in self.handed if h.key == key), None)
        if found is None:
            return self, ()
        settlement = make(found)
        rest = tuple(h for h in self.handed if h.key != key)
        return replace(self, handed=rest), (settlement,)


# meiva:note
# The generation a delivery event carries, or None for an event that names none (activity text, tool
# calls). A turn's completion that an adapter does not stamp yet carries 0.
def event_generation(event: BridgeEvent) -> int | None:
    match event:
        case (
            InputReceived(generation=generation)
            | InputInContext(generation=generation)
            | InputRejected(generation=generation)
            | InputLost(generation=generation)
            | TurnStarted(generation=generation)
            | TurnCompleted(generation=generation)
            | AssistantText(generation=generation)
            | SessionFailed(stream_end=StreamEnd(generation=generation))
            | InterruptConfirmed(generation=generation)
        ):
            return generation
        case _:
            return None


# meiva:note
# What reconciling the unsettled inputs against the harness's durable record decided, per input and in
# the order they were handed over. `commit`: the record holds it in the model's context, so it settles
# like an acknowledgement. `requeue`: the record has no trace of it, so it goes back to the queue at its
# original position and is delivered again, the only case that may deliver twice. `keep`: the harness
# stored it and delivers it by itself, so it stays claimed and its later facts settle it. `unknown`: the
# record cannot tell (Antigravity records only steered inputs), so it is consumed with the marker.
@dataclass(frozen=True, slots=True)
class Reconciled:
    commit: tuple[Handed, ...] = ()
    requeue: tuple[Handed, ...] = ()
    keep: tuple[Handed, ...] = ()
    unknown: tuple[Handed, ...] = ()


def plan_reconciliation(
    handed: Sequence[Handed], answers: Mapping[str, Reconciliation], *, direct: bool = False
) -> Reconciled:
    missing = [h.key for h in handed if h.key not in answers]
    if missing and not direct:
        raise ValueError(f"the harness gave no reconciliation answer for {missing}")
    commit: list[Handed] = []
    requeue: list[Handed] = []
    keep: list[Handed] = []
    unknown: list[Handed] = []
    for entry in handed:
        match _input_disposition(answers.get(entry.key, Reconciliation.UNKNOWN), direct=direct):
            case RowDisposition.CONSUME:
                commit.append(entry)
            case RowDisposition.DEFER:
                requeue.append(entry)
            case RowDisposition.UNKNOWN:
                unknown.append(entry)
            case None:
                keep.append(entry)
    return Reconciled(tuple(commit), tuple(requeue), tuple(keep), tuple(unknown))


# meiva:note
# One wake's rows and the pre-turn hooks' note are one input, so the model's first request holds all of
# them: each row's text in queue order, then the note, as blocks of the one input (a native request
# carries the same messages in one call). Handing them over one by one made the first input open the
# turn alone and every other one run as a turn of its own about a second later (Claude Code), or reach
# the model only after its first request had gone out (Codex, Antigravity): the agent first answered a
# passive note or a hook note and only then the person. The rows settle together with the one
# acknowledgement.
#
# What one reservation hands the harness: always one input. The synthetic inputs' text comes first (a
# restart or resume note, a context reset, a continuation: system hints the model needs before the
# messages), then each row in queue order, then the hook note (a native request carries hook messages
# after the messages), each its own text block with a row's images right behind its text. The synthetic
# inputs ride in it and settle with it. A row with no text settles at once. A wake with row text is named by its
# first row that is not passive, and `folded` is what to hand back if the input is refused, lost or not
# taken. A wake with no row text is named by its first synthetic input and is itself a synthetic input
# (no row names it), so a refusal hands it back whole, text and all, and `folded` is
# empty; `prompts` is the text each synthetic input is handed back under. `group` is the merged input
# when it carries several rows, which is what must be marked so a crash can rebuild it. The images of
# the input are bounded together, not per row. Passive rows alone are never handed over (they wait for the
# next input that is not passive), so when every row with text is passive, whatever else the wake
# holds being an empty message, they are `held`: the caller returns them to the queue.
# meiva:link agent/graph/docs/harness-turn.md
@dataclass(frozen=True, slots=True)
class WakePlan:
    handed: tuple[Handed, ...]
    inputs: tuple[HarnessInput, ...]
    settled_now: tuple[Handed, ...]
    group: Handed | None
    folded: tuple[tuple[Handed, str], ...] = ()
    prompts: Mapping[str, str] = MappingProxyType({})
    held: tuple[Handed, ...] = ()


def plan_wake(
    synthetic: Sequence[tuple[Handed, str]],
    rows: Sequence[tuple[Handed, str, bool]],
    images: Mapping[str, tuple[ImageBlock, ...]],
    *,
    hook_notes_key: str,
    inline_image_text: Mapping[str, str] = MappingProxyType({}),
) -> WakePlan:
    parts = [(entry, text, passive) for entry, text, passive in rows if text.strip()]
    settled_now = tuple(entry for entry, text, _ in rows if not text.strip())
    held = tuple(entry for entry, _, _ in parts) if all(p for _, _, p in parts) else ()
    parts = [] if held else parts
    prompts = {entry.key: prompt for entry, prompt in synthetic}
    ordered = _in_wake_order(synthetic, parts, hook_notes_key)
    if not ordered:
        return WakePlan((), (), settled_now, None, held=held)
    wake = merge_handed([(entry, passive) for entry, _, passive in ordered])
    wake_input = _wake_input(wake, ordered, images, hook_notes_key, inline_image_text)
    if not parts:
        return WakePlan(
            (wake,),
            (wake_input,),
            settled_now,
            None,
            prompts={**prompts, wake.key: wake_input.text},
            held=held,
        )
    return WakePlan(
        (wake,),
        (wake_input,),
        settled_now,
        wake if wake.carried else None,
        tuple(synthetic),
        prompts,
    )


# meiva:note
# The hints and the rows in queue order, then the hook notes: the order of the blocks of the input.
def _in_wake_order(
    synthetic: Sequence[tuple[Handed, str]],
    parts: Sequence[tuple[Handed, str, bool]],
    hook_notes_key: str,
) -> list[tuple[Handed, str, bool]]:
    notes = [(e, p, True) for e, p in synthetic if e.key.startswith(hook_notes_key)]
    hints = [(e, p, True) for e, p in synthetic if not e.key.startswith(hook_notes_key)]
    return [*hints, *parts, *notes]


# meiva:note
# The one input of a wake: a text block per hint, per row and per hook note, in that order, and the
# images of a row right behind its text block. The images are bounded together; a note that some were
# left out follows the last row, before the hook notes.
def _wake_input(
    wake: Handed,
    parts: Sequence[tuple[Handed, str, bool]],
    images: Mapping[str, tuple[ImageBlock, ...]],
    hook_notes_key: str,
    inline_image_text: Mapping[str, str],
) -> HarnessInput:
    kept, skipped = fit_input_images([images.get(entry.key, ()) for entry, _, _ in parts])
    blocks: list[InputBlock] = []
    notes_from = len(parts) - sum(e.key.startswith(hook_notes_key) for e, _, _ in parts)
    for index, ((entry, text, _), fits) in enumerate(zip(parts, kept, strict=True)):
        if skipped and index == notes_from:
            blocks.append(TextBlock(skipped_images_note(skipped)))
        complete = len(fits) == len(images.get(entry.key, ()))
        rendered = inline_image_text.get(entry.key, text) if complete else text
        if rendered.strip():
            blocks.append(TextBlock(rendered))
        blocks.extend(fits)
    if skipped and notes_from == len(parts):
        blocks.append(TextBlock(skipped_images_note(skipped)))
    return HarnessInput(wake.key, tuple(blocks))


# meiva:link agent/graph/docs/harness-turn.md
class TurnProtocol:
    def __init__(self, *, explicit_visibility: bool, non_human_wake: bool) -> None:
        self._explicit_visibility = explicit_visibility
        self.non_human_wake = non_human_wake
        self.has_activity = False
        self.has_delivered_output = False
        self._replied = False
        self._unmarked_tail = False
        self._empty_reply = False

    def observe(self, event: BridgeEvent) -> bool:
        match event:
            case AssistantText(text=text):
                self._check_reply(text)
                self.has_delivered_output = True
            case ToolUse(parent_tool_use_id=None):
                self._unmarked_tail = False
                self.has_delivered_output = True
            case TextDelta() | ToolResult(parent_tool_use_id=None):
                self.has_delivered_output = True
            case ReasoningDelta() | ReasoningText() | TextBlockCompleted():
                pass
            case TurnStarted(origin=TurnOrigin.HARNESS, record_start=int()):
                pass
            case TurnStarted() | InputInContext() | TurnCompleted() | ContextCompacted():
                return True
            case _:
                return False
        self.has_activity = True
        return True

    def completed(self, turn: HarnessTurn) -> None:
        if not turn.interrupted and not turn.is_error:
            if not self._replied and not self._unmarked_tail and turn.text.strip():
                self._check_reply(turn.text)
            self._empty_reply = not self._replied and not self._unmarked_tail
        else:
            self._empty_reply = False
        self._replied = False

    def _check_reply(self, text: str) -> None:
        if not text.strip():
            return
        if self._explicit_visibility:
            marked = parse_reply_visibility(text) is not None
            self._unmarked_tail = not marked
            if marked:
                self._replied = True
        else:
            self._replied = True

    def take_invalid_reply(self) -> bool:
        unmarked, self._unmarked_tail = self._unmarked_tail, False
        return unmarked and not self.non_human_wake

    def take_empty_reply(self) -> bool:
        empty, self._empty_reply = self._empty_reply, False
        return empty and not self.non_human_wake


RESUME_AFTER_RESTART = (
    "The process running you was restarted while you were handling the messages above, so the "
    "turn you were in was interrupted. Continue from where you stopped."
)


@dataclass(frozen=True, slots=True)
class HaltedSettlement:
    requeued: tuple[int, ...]
    answered_in_record: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HaltedInputs:
    to_requeue: tuple[Handed, ...]
    commit_answered: tuple[Handed, ...]
    answered_keys: tuple[str, ...]


def partition_halted_inputs(
    committed: Sequence[Handed],
    taken_back: Sequence[Handed],
    unsettled_in_record: Sequence[Handed],
    unsettled_requeue: Sequence[Handed],
    answered_keys: frozenset[str],
) -> HaltedInputs:
    answered: list[str] = []
    commit_answered: list[Handed] = []
    to_requeue: list[Handed] = []
    for entry in committed:
        if entry.key in answered_keys:
            answered.append(entry.key)
        else:
            to_requeue.append(entry)
    to_requeue.extend(taken_back)
    for entry in unsettled_in_record:
        if entry.key in answered_keys:
            commit_answered.append(entry)
            answered.append(entry.key)
        else:
            to_requeue.append(entry)
    to_requeue.extend(unsettled_requeue)
    return HaltedInputs(
        to_requeue=tuple(to_requeue),
        commit_answered=tuple(commit_answered),
        answered_keys=tuple(dict.fromkeys(answered)),
    )


def pop_committed_for_halt(by_turn: dict[str, list[Handed]], turn_id: str | None) -> list[Handed]:
    if turn_id:
        return [*by_turn.pop(turn_id, []), *by_turn.pop("", [])]
    committed = [entry for items in by_turn.values() for entry in items]
    by_turn.clear()
    return committed


def split_reconciled_for_halt(
    unsettled: Sequence[Handed], plan: Reconciled | None
) -> tuple[list[Handed], list[Handed]]:
    if plan is None:
        return list(unsettled), []
    return [*plan.commit, *plan.unknown], list(plan.requeue)


def group_handed_rows(rows: Sequence[tuple[str, Handed, bool]]) -> list[Handed]:
    by_key: dict[str, list[tuple[Handed, bool]]] = {}
    for key, handed, passive in rows:
        by_key.setdefault(key, []).append((handed, passive))
    return [replace(merge_handed(parts), key=key) for key, parts in by_key.items()]
