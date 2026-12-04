import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.history.runtime_locators import source_key
from base.api_contracts.runtime_event import RuntimeEventV2, Seq


@pytest.mark.parametrize("value", [1, True, "01", "-1", "1\n", "9223372036854775808"])
def test_wire_seq_rejects_noncanonical_values(value: object) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(Seq).validate_python(value)


def test_wire_seq_preserves_bigint_and_source_keys_use_entity_identity() -> None:
    assert TypeAdapter(Seq).validate_python("9223372036854775807") == "9223372036854775807"
    first = source_key(42, "thread", "item-1", "reply")
    assert len(first) == 43
    assert first == source_key(42, "thread", "item-1", "reply")
    assert first != source_key(42, "thread", "item-2", "reply")
    assert first != source_key(43, "thread", "item-1", "reply")


def test_public_event_keeps_identity_during_body_unavailability() -> None:
    raw = {
        "schema_version": 2,
        "agent_id": 42,
        "seq": "9007199254740993",
        "epoch": 0,
        "context_id": "context",
        "kind": "reply",
        "source_key": source_key(42, "thread", "item", "reply"),
        "turn_id": None,
        "block_id": None,
        "provenance": "provider",
        "started_at": None,
        "ended_at": None,
        "body_state": "revision_pending",
    }
    offline = RuntimeEventV2.model_validate(raw)
    ready = RuntimeEventV2.model_validate(
        {**raw, "body_state": "available", "body": {"type": "text", "text": "source"}}
    )
    assert (offline.seq, offline.source_key) == (ready.seq, ready.source_key)
    assert offline.body is None
    with pytest.raises(ValidationError):
        _ = RuntimeEventV2.model_validate({**raw, "schema_version": 3})
    with pytest.raises(ValidationError):
        _ = RuntimeEventV2.model_validate({**raw, "seq": "0"})
    with pytest.raises(ValidationError):
        _ = RuntimeEventV2.model_validate({**raw, "body": {"type": "text", "text": "unverified"}})
