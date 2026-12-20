from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.jsonl import read_jsonl_rows
from meiva_meta_harness.harness.session.transcript.drafts import (
    InboundPart,
    Projection,
    SentInput,
    TimelineDraft,
)
from meiva_meta_harness.harness.session.transcript.entries import AnyEntry
from meiva_meta_harness.harness.session.transcript.projection import Projector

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
