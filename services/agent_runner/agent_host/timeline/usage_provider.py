# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass

from base.agents.history.transcript_timeline.record.harness import entry_reader
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import Usage
from base.lm.harness.antigravity.mapping import PlannerRow, has_planner_tokens, planner_tokens
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AnyEntry,
    Failure,
    HumanInput,
    Interrupt,
    Notice,
    TokenUsage,
    TurnEnd,
)
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from services.agent_runner.agent_host.scheduling.record_recovery.files import record_identity


@dataclass(frozen=True, slots=True)
class WitnessedRow(FileRow):
    content_digest: str
    first_sealed_order: int | None = None


@dataclass(frozen=True, slots=True)
class RecordUsage:
    units: tuple[tuple[Usage, int], ...]
    closed: bool
    identityless_units: int = 0


def read_provider_usage(
    harness: str, rows: Sequence[WitnessedRow], earlier_keys: Set[str]
) -> RecordUsage:
    if not rows:
        return RecordUsage((), closed=False)
    if harness == "antigravity":
        return _antigravity_usage(rows, earlier_keys)
    entries = entry_reader(harness, UnreadRows()).entries(rows)
    if harness == "codex":
        return _codex_usage(rows[0], entries)
    return _claude_usage(rows, entries)


def codex_turn_superseded(rows: Sequence[WitnessedRow], turn: str) -> bool:
    if not rows or _codex_root_opening(rows[0]) != turn:
        return False
    opening_order = rows[0].first_sealed_order
    if opening_order is None:
        return False
    return any(
        (order := row.first_sealed_order) is not None
        and order > opening_order
        and (successor := _codex_root_opening(row)) is not None
        and successor != turn
        for row in rows[1:]
    )


def _codex_root_opening(row: FileRow) -> str | None:
    payload = row.row.get("payload")
    if (
        row.row.get("type") != "event_msg"
        or not is_object_dict(payload)
        or payload.get("type") != "task_started"
        or not isinstance(turn := payload.get("turn_id"), str)
        or not turn
        or not _root_attribution(payload, turn)
    ):
        return None
    return turn


def _root_attribution(payload: Mapping[str, object], turn: str) -> bool:
    if payload.get("root_turn_id") != turn or payload.get("parent_turn_id") is not None:
        return False
    if payload.get("turn_trigger") is not None:
        return False
    nested = payload.get("turn_attribution")
    return nested is None or (
        is_object_dict(nested)
        and nested.get("turn_id") == turn
        and nested.get("root_turn_id") == turn
        and nested.get("parent_turn_id") is None
        and nested.get("turn_trigger") is None
        and "turn_attribution" not in nested
    )


def _codex_usage(first: FileRow, entries: Sequence[AnyEntry]) -> RecordUsage:
    payload = first.row.get("payload")
    if not is_object_dict(payload) or not isinstance(named := payload.get("turn_id"), str):
        return RecordUsage((), closed=False)
    scoped = [entry for entry in entries if entry.record == MAIN_RECORD and entry.turn == named]
    samples = {
        entry.message_ref: entry.usage
        for entry in scoped
        if isinstance(entry, TokenUsage) and _metered(entry.usage)
    }
    return RecordUsage(
        tuple((step, 1) for step in samples.values()),
        any(isinstance(entry, (TurnEnd, Interrupt, Failure)) for entry in scoped),
    )


def _claude_usage(rows: Sequence[FileRow], entries: Sequence[AnyEntry]) -> RecordUsage:
    records = {row.offset: row.row for row in rows}
    samples: dict[str, Usage] = {}
    unproved: set[str] = set()
    closed = False
    for entry in entries:
        if entry.record != MAIN_RECORD:
            continue
        if _claude_closed(entry, rows[0].offset):
            closed = True
            break
        if isinstance(entry, TokenUsage):
            if entry.reliable and _has_claude_metering(records[entry.order.seq]):
                samples[entry.message_ref] = entry.usage
            else:
                unproved.add(entry.message_ref)
    if not samples or unproved.difference(samples):
        return RecordUsage((), closed)
    usage = sum(samples.values(), Usage())
    return RecordUsage(((usage, len(samples)),) if _metered(usage) else (), closed)


def _claude_closed(entry: AnyEntry, start: int) -> bool:
    return isinstance(entry, (TurnEnd, Interrupt, Failure)) or (
        entry.order.seq != start
        and (
            (isinstance(entry, HumanInput) and not entry.joined_running_turn)
            or (isinstance(entry, Notice) and entry.opens_turn)
        )
    )


def _has_claude_metering(row: Mapping[str, object]) -> bool:
    message = row.get("message")
    usage = message.get("usage") if is_object_dict(message) else None
    return is_object_dict(usage) and all(
        type(usage.get(key)) is int for key in ("input_tokens", "output_tokens")
    )


def _metered(usage: Usage) -> bool:
    return bool(usage.input_tokens or usage.output_tokens)


def _antigravity_usage(rows: Sequence[WitnessedRow], earlier_keys: Set[str]) -> RecordUsage:
    planner, closed = _antigravity_planner_rows(rows, earlier_keys)
    identityless = sum(is_identityless for is_identityless, _ in planner)
    units: list[tuple[Usage, int]] = []
    for revisions in planner.values():
        _, usage = max(
            (_antigravity_metering(step) for step in reversed(revisions)),
            key=lambda sample: sample[0],
        )
        if usage is None:
            return RecordUsage((), closed, identityless)
        units.append((usage, 1))
    return RecordUsage(tuple(units), closed, identityless)


def _antigravity_planner_rows(
    rows: Sequence[WitnessedRow], earlier_keys: Set[str]
) -> tuple[dict[tuple[bool, str], list[dict[str, object]]], bool]:
    opening, *following = rows
    opening_id = record_identity("antigravity", opening.row)
    seen = {opening.content_digest}
    planner: dict[tuple[bool, str], list[dict[str, object]]] = {}
    closed = False
    for row in following:
        if row.content_digest in seen:
            continue
        seen.add(row.content_digest)
        identity = record_identity("antigravity", row.row)
        if identity is not None and identity in earlier_keys:
            continue
        if _antigravity_turn_opening(row):
            if identity is None or identity != opening_id:
                return planner, True
            continue
        if row.row.get("type") != "PLANNER_RESPONSE" or row.row.get("status") != "DONE":
            continue
        key = (identity is None, identity or row.content_digest)
        if closed and key not in planner:
            continue
        step = dict(row.row)
        planner.setdefault(key, []).append(step)
        closed = closed or PlannerRow(row.offset, step, None, None, 0).terminal
    return planner, closed


def _antigravity_turn_opening(row: FileRow) -> bool:
    kind = row.row.get("type")
    return kind == "USER_INPUT" or (
        kind == "SYSTEM_MESSAGE"
        and any(
            isinstance(entry, Notice)
            for entry in entry_reader("antigravity", UnreadRows()).entries((row,))
        )
    )


def _antigravity_metering(step: dict[str, object]) -> tuple[tuple[bool, bool, bool], Usage | None]:
    if not has_planner_tokens(step):
        return (False, False, False), None
    usage = planner_tokens(step)
    return (True, _metered(usage), type(step.get("cache_read_tokens")) is int), usage
