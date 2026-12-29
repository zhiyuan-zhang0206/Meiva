import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.runtime.events import Seq


@pytest.mark.parametrize("value", [1, True, "01", "-1", "1\n", "9223372036854775808"])
def test_wire_seq_rejects_noncanonical_values(value: object) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(Seq).validate_python(value)


def test_wire_seq_preserves_bigint() -> None:
    assert TypeAdapter(Seq).validate_python("9223372036854775807") == "9223372036854775807"
