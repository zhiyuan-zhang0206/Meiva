# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Mapping, Sequence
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
class RecordUsage:
    units: tuple[tuple[Usage, int], ...]
    closed: bool


def read_provider_usage(harness: str, rows: Sequence[FileRow]) -> RecordUsage:
    if not rows:
        return RecordUsage((), closed=False)
    if harness == "antigravity":
        return _antigravity_usage(rows)
    entries = entry_reader(harness, UnreadRows()).entries(rows)
    if harness == "codex":
        return _codex_usage(rows[0], entries)
    return _claude_usage(rows, entries)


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


def _antigravity_usage(rows: Sequence[FileRow]) -> RecordUsage:
    planner: list[Usage] = []
    seen: set[str] = set()
    missing = False
    closed = False
    for row in rows[1:]:
        raw = row.row
        if _antigravity_turn_opening(row):
            closed = True
            break
        if raw.get("type") != "PLANNER_RESPONSE" or raw.get("status") != "DONE":
            continue
        if (identity := record_identity("antigravity", raw)) is not None:
            if identity in seen:
                continue
            seen.add(identity)
        step = dict(raw)
        if has_planner_tokens(step):
            usage = planner_tokens(step)
            if usage.input_tokens or usage.output_tokens:
                planner.append(usage)
        else:
            missing = True
        if PlannerRow(row.offset, step, None, None, 0).terminal:
            closed = True
            break
    return RecordUsage(() if missing else tuple((step, 1) for step in planner), closed)


def _antigravity_turn_opening(row: FileRow) -> bool:
    kind = row.row.get("type")
    return kind == "USER_INPUT" or (
        kind == "SYSTEM_MESSAGE"
        and any(
            isinstance(entry, Notice)
            for entry in entry_reader("antigravity", UnreadRows()).entries((row,))
        )
    )
