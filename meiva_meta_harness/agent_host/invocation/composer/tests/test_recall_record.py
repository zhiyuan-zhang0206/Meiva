from __future__ import annotations

from meiva_meta_harness.agent_host.invocation.composer.recall_record import (
    NOTHING_OFFERED,
    RecallOffer,
    RecallRecords,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT


def test_a_record_accumulates_what_was_named_but_not_the_note_text() -> None:
    records = RecallRecords()
    records.add(AGENT, RecallOffer(("first",), frozenset({"review"}), {"a.md": "old"}))
    records.add(AGENT, RecallOffer(("second",), frozenset({"deploy"}), {"a.md": "new"}))
    seen = records.seen(AGENT)
    assert seen.skills == {"review", "deploy"}
    assert dict(seen.memory) == {"a.md": "new"}
    assert seen.notes == ()


def test_records_are_kept_and_cleared_per_agent() -> None:
    records = RecallRecords()
    for agent in (AGENT, OTHER_AGENT):
        records.add(agent, RecallOffer(skills=frozenset({"review"})))
    records.clear(AGENT)
    assert records.seen(AGENT) == NOTHING_OFFERED
    assert records.seen(OTHER_AGENT).skills == {"review"}
