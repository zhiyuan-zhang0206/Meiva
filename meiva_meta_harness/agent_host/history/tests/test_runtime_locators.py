import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.runtime_event import Seq
from base.api_contracts.runtime_locators import source_key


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
