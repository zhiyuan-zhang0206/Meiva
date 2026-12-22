from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.drafts import (
    InboundPart,
    Projection,
    SentInput,
    TimelineDraft,
)
from base.lm.harness.session.transcript.entries import AnyEntry
from base.lm.harness.session.transcript.projection import Projector

FIXTURES = Path(__file__).parent / "fixtures"

CHILD_THREAD = "00000000-0000-7000-8000-000000000111"
LATE_COMMAND = "exec-00000000-0000-7000-8000-000000000074"

type Obj = dict[str, object]


def as_obj(value: object) -> Obj:
    assert is_object_dict(value)
    return value


def as_list(value: object) -> list[object]:
    assert is_object_list(value)
    return value


# meiva:note
# The rows of a CLI's JSONL record, all parsed at once so a batch of inputs is judged with one read.
# A malformed line is an error, because skipping it could turn a recorded input into a re-delivery,
# with one exception: the last line when the file does not end in a newline. A process killed
# mid-write leaves exactly that half line, and a half line records nothing that was complete.
def read_jsonl_rows(path: Path) -> list[dict[str, object]]:
    text = path.read_text()
    lines = text.split("\n")
    unterminated = None if text.endswith("\n") or not text else len(lines)
    rows: list[dict[str, object]] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            parsed = object_of(json.loads, line)
        except json.JSONDecodeError:
            if number == unterminated:
                continue
            raise
        if not is_object_dict(parsed):
            raise ValueError(f"{path}:{number}: a record row is not an object")
        rows.append(parsed)
    return rows


def load_lines(relative: str) -> list[Obj]:
    return read_jsonl_rows(FIXTURES / relative)


def completed_items(rows: list[Obj], item_type: str) -> list[Obj]:
    completed = [
        payload
        for row in rows
        if row["type"] == "event_msg"
        and (payload := as_obj(row["payload"]))["type"] == "item_completed"
    ]
    return [payload for payload in completed if as_obj(payload["item"])["type"] == item_type]


def sent(wire_id: str, text: str, *, key: str | None = None) -> SentInput:
    ref = f"inbound-{wire_id}"
    return SentInput(key or f"input-{wire_id}", wire_id, text, (InboundPart(ref, text),))


def project(
    entries: Iterable[AnyEntry], *inputs: SentInput, known_keys: Iterable[str] = ()
) -> tuple[Projector, Projection]:
    projector = Projector(known_keys=known_keys)
    for one in inputs:
        projector.register(one)
    return projector, projector.feed(entries)


def arrival(projection: Projection) -> list[TimelineDraft]:
    return list(projection.drafts)


def kinds(projection: Projection) -> list[str]:
    return [draft.kind.value for draft in arrival(projection)]
