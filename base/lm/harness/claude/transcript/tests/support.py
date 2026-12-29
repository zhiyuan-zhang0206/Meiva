from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import cast

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.session.transcript.drafts import (
    InboundPart,
    Projection,
    SentInput,
    TimelineDraft,
)
from base.lm.harness.session.transcript.entries import AnyEntry
from base.lm.harness.session.transcript.projection import Projector

FIXTURES = Path(__file__).parent / "fixtures"


def now_ns() -> int:
    return time.time_ns()


def _object(text: str) -> dict[str, object]:
    raw = cast("object", json.loads(text))
    assert is_object_dict(raw)
    return raw


def rows(scenario: str, record: str | None = None) -> list[dict[str, object]]:
    name = f"{scenario}/subagents/{record}.jsonl" if record else f"{scenario}/main.jsonl"
    path = next(
        path for path in FIXTURES.rglob("*.jsonl") if path.relative_to(FIXTURES).as_posix() == name
    )
    return [_object(line) for line in path.read_text().splitlines()]


def parse_all(
    raw_rows: Iterable[Mapping[str, object]],
    state: ParseState | None = None,
    *,
    first_line: int = 0,
) -> tuple[ParseState, list[AnyEntry]]:
    current = state or ParseState()
    entries: list[AnyEntry] = []
    for line, raw in enumerate(raw_rows, start=first_line):
        current, parsed = parse_row(current, raw, line=line)
        entries.extend(parsed)
    return current, entries


def entries_of(scenario: str, record: str | None = None) -> list[AnyEntry]:
    return parse_all(rows(scenario, record))[1]


def sent(wire_id: str, key: str, text: str, parts: Sequence[InboundPart] = ()) -> SentInput:
    return SentInput(
        key=key,
        wire_id=wire_id,
        text=text,
        parts=tuple(parts) or (InboundPart(ref=f"{key}-row", text=text),),
    )


def project(
    entries: Iterable[AnyEntry],
    inputs: Sequence[SentInput] = (),
    *,
    known_keys: Iterable[str] = (),
) -> tuple[Projector, Projection]:
    projector = Projector(known_keys=known_keys)
    for item in inputs:
        projector.register(item)
    return projector, projector.feed(entries)


def in_order(drafts: Iterable[TimelineDraft]) -> list[TimelineDraft]:
    return list(drafts)


def interleaved(scenario: str, records: Sequence[str]) -> list[AnyEntry]:
    tagged = [
        (raw["timestamp"], 0, line, raw)
        for line, raw in enumerate(rows(scenario))
        if "timestamp" in raw
    ]
    for index, record in enumerate(records, start=1):
        tagged += [
            (raw["timestamp"], index, line, raw)
            for line, raw in enumerate(rows(scenario, record))
            if "timestamp" in raw
        ]
    state = ParseState()
    entries: list[AnyEntry] = []
    for _, _, line, raw in sorted(tagged, key=lambda item: (str(item[0]), item[1], item[2])):
        state, parsed = parse_row(state, raw, line=line)
        entries.extend(parsed)
    return entries


def kinds(drafts: Iterable[TimelineDraft]) -> list[str]:
    return [draft.kind.value for draft in drafts]
