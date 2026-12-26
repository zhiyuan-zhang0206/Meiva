from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from base.lm.harness.antigravity.transcript.parse import ParseState, parse_row, wire_id
from base.lm.harness.session.transcript.drafts import InboundPart, SentInput
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AnyEntry,
    Failure,
    HumanInput,
    Notice,
    Order,
    TurnEnd,
    TurnEndReason,
)
from base.lm.harness.session.transcript.projection import (
    LedgerTurn,
    Projector,
    TurnLedger,
)


class LedgerRow(Protocol):
    @property
    def offset(self) -> int: ...

    @property
    def end(self) -> int: ...

    @property
    def row(self) -> Mapping[str, object]: ...


AGY_FAILED_STATUSES = frozenset({"ERROR", "INVALID", "FAILED", "CANCELED", "CANCELLED"})


@dataclass(frozen=True, slots=True)
class AgyLedgerTurn:
    turn: LedgerTurn
    start: int
    end: int
    planner_offsets: tuple[int, ...]
    steered_offsets: tuple[int, ...]
    started_raw: object
    ended_raw: object
    failure_detail: str | None
    pending_failure: bool = False


# meiva:note
# What opened a turn: one of our inputs ("input"), a human row that is not one of our inputs
# ("foreign": typed into the CLI, or bound to a key this host no longer knows), or the CLI itself
# ("cli"). Only an "input" turn takes a steer, so a turn's inputs pair one to one with its start
# and steered offsets.
type _Opener = Literal["input", "foreign", "cli"]


class _State:
    __slots__ = (
        "closed",
        "end",
        "ended",
        "failed_offset",
        "failure",
        "name",
        "origin",
        "planners",
        "start",
        "started",
        "steered",
    )

    started: object
    ended: object

    def __init__(self, name: str, origin: _Opener, start: int, end: int) -> None:
        self.name, self.origin, self.start, self.end = name, origin, start, end
        self.planners: list[int] = []
        self.steered: list[int] = []
        self.started = None
        self.ended = None
        self.failure: str | None = None
        self.failed_offset: int | None = None
        self.closed = False

    @property
    def pending_failure(self) -> bool:
        return not self.closed and self.failed_offset is not None


def _stamp(row: Mapping[str, object]) -> object:
    return next(
        (row[key] for key in ("created_at", "timestamp") if key in row),
        None,
    )


def _emit_turn_end(
    entries: list[AnyEntry], state: _State, offset: int, reason: TurnEndReason
) -> None:
    state.closed = True
    entries.append(
        TurnEnd(
            key=f"{state.name}:end:{offset}",
            order=Order(offset, 999),
            record=MAIN_RECORD,
            turn=state.name,
            reason=reason,
        )
    )


def _flush_pending_failure(entries: list[AnyEntry], state: _State | None) -> None:
    if state is None or state.closed or state.failed_offset is None:
        return
    _emit_turn_end(entries, state, state.failed_offset, TurnEndReason.FAILED)


def _open_state(
    row: LedgerRow, origin: _Opener, states: dict[str, _State], order: list[str]
) -> _State:
    name = f"agy:{row.offset}"
    state = _State(name, origin, row.offset, row.offset)
    states[name] = state
    order.append(name)
    return state


def _add_entries(
    entries: list[AnyEntry],
    row: LedgerRow,
    parsed: Sequence[AnyEntry],
    state: _State,
    *,
    steered: AnyEntry | None = None,
) -> None:
    entries.extend(
        replace(
            entry,
            turn=state.name,
            **(
                {"joined_running_turn": entry is steered or entry.joined_running_turn}
                if isinstance(entry, HumanInput)
                else {}
            ),
        )
        for entry in parsed
    )
    raw = _stamp(row.row)
    state.started = raw if state.started is None else state.started
    state.ended = raw if raw is not None else state.ended
    if state.closed:
        return
    kind = row.row.get("type")
    if kind == "PLANNER_RESPONSE":
        status = row.row.get("status")
        if status in AGY_FAILED_STATUSES:
            state.failed_offset = row.offset
        elif status == "DONE":
            state.planners.append(row.offset)
            state.end = row.end
            # A completed planner step supersedes any earlier transient error in this turn.
            state.failed_offset = None
            state.failure = None
            if _closes_turn(state, row.row):
                _emit_turn_end(entries, state, row.offset, TurnEndReason.COMPLETED)
    elif kind == "ERROR_MESSAGE":
        state.failed_offset = row.offset


def _closes_turn(state: _State, row: Mapping[str, object]) -> bool:
    if row.get("tool_calls"):
        return False
    if state.origin != "cli":
        return True
    text = row.get("content")
    return isinstance(text, str) and bool(text.strip())


type _Sink = tuple[list[AnyEntry], dict[str, _State], list[str]]


def _human_row(
    row: LedgerRow,
    human: HumanInput,
    current: _State | None,
    wires: Mapping[str, str],
    sink: _Sink,
) -> _State:
    entries, states, order = sink
    _flush_pending_failure(entries, current)
    key = wires.get(human.wire_id) if isinstance(human.wire_id, str) else None
    if key is not None and current is not None and current.origin == "input" and not current.closed:
        current.steered.append(row.offset)
        _add_entries(entries, row, (human,), current, steered=human)
        return current
    state = _open_state(row, "foreign" if key is None else "input", states, order)
    _add_entries(entries, row, (human,), state)
    return state


def _notice_row(
    row: LedgerRow,
    notice: Notice,
    current: _State | None,
    sink: _Sink,
) -> _State:
    entries, states, order = sink
    _flush_pending_failure(entries, current)
    if current is None or current.closed:
        current = _open_state(row, "cli", states, order)
    _add_entries(entries, row, (notice,), current)
    return current


def _row_failure_detail(row: Mapping[str, object]) -> str | None:
    kind = row.get("type")
    status = row.get("status")
    if kind == "PLANNER_RESPONSE" and status in AGY_FAILED_STATUSES:
        error = row.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
        return f"Antigravity PLANNER_RESPONSE ended with status {status}"
    if kind == "ERROR_MESSAGE":
        error = row.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
        content = row.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        return f"Antigravity ERROR_MESSAGE without error text (status={status})"
    return None


def _other_row(
    row: LedgerRow,
    parsed: Sequence[AnyEntry],
    current: _State,
    entries: list[AnyEntry],
) -> None:
    if not current.closed:
        failure = next((entry for entry in parsed if isinstance(entry, Failure)), None)
        if failure is not None and failure.message.strip():
            current.failure = failure.message
        elif (fallback := _row_failure_detail(row.row)) is not None:
            current.failure = fallback
        if failure is not None:
            # Defer ERROR_MESSAGE until the turn actually ends; otherwise Projector._close
            # latches a transient retryable error as FAILED before a later DONE planner arrives.
            parsed = tuple(entry for entry in parsed if not isinstance(entry, Failure))
    _add_entries(entries, row, parsed, current)


def agy_ledger(rows: Sequence[LedgerRow], input_keys: Sequence[str]) -> tuple[AgyLedgerTurn, ...]:
    """Fold Antigravity's record rows through the shared projection and turn ledger."""
    projector = Projector()
    for key in input_keys:
        projector.register(
            SentInput(key=key, wire_id=wire_id(key), text="", parts=(InboundPart(key, ""),))
        )
    wires = {wire_id(key): key for key in input_keys}
    parse_state = ParseState()
    entries: list[AnyEntry] = []
    states: dict[str, _State] = {}
    order: list[str] = []
    sink: _Sink = (entries, states, order)
    current: _State | None = None
    for row in rows:
        parse_state, parsed = parse_row(parse_state, row.row, offset=row.offset)
        human = next((entry for entry in parsed if isinstance(entry, HumanInput)), None)
        notice = next((entry for entry in parsed if isinstance(entry, Notice)), None)
        if human is not None:
            current = _human_row(row, human, current, wires, sink)
        elif notice is not None:
            current = _notice_row(row, notice, current, sink)
        elif current is not None:
            _other_row(row, parsed, current, entries)
    ledger = TurnLedger().fold(projector.feed(entries, release_held=True))
    by_name = {turn.turn: turn for turn in ledger.turns}
    return tuple(
        AgyLedgerTurn(
            by_name[state.name],
            state.start,
            state.end,
            tuple(state.planners),
            tuple(state.steered),
            state.started,
            state.ended,
            state.failure,
            pending_failure=state.pending_failure,
        )
        for name in order
        if (state := states[name]).name in by_name
    )
