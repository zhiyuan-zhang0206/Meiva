from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from meiva_meta_harness.harness.claude.delivery import key_uuid
from meiva_meta_harness.harness.claude.transcript.parse import ParseState, parse_row
from meiva_meta_harness.harness.session.transcript.drafts import InboundPart, SentInput
from meiva_meta_harness.harness.session.transcript.entries import AnyEntry
from meiva_meta_harness.harness.session.transcript.projection import Projector, TurnLedger

# meiva:note
# The turns of a stretch of a Claude Code record and the inputs each consumed, read with the one
# record projection. `rows` are the record's rows in file order with each row's byte offset;
# `input_keys` are the keys of the inputs we sent, recognised by the uuid derived from each key.
# meiva:link docs/decisions/2026-12-18-external-cli-owns-its-truth.md


def claude_ledger(
    rows: Iterable[tuple[int, Mapping[str, object]]], input_keys: Sequence[str]
) -> TurnLedger:
    projector = Projector()
    for key in input_keys:
        projector.register(
            SentInput(key=key, wire_id=key_uuid(key), text="", parts=(InboundPart(key, ""),))
        )
    state = ParseState()
    entries: list[AnyEntry] = []
    for offset, raw in rows:
        state, parsed = parse_row(state, raw, line=offset)
        entries.extend(parsed)
    return TurnLedger().fold(projector.feed(entries, release_held=True))
