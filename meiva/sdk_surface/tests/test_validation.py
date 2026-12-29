from __future__ import annotations

import pytest

from meiva.sdk_surface.context.validation import coerce_str, coerce_typed


class TestCoerceStr:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param(("one",), "one", id="one-element-tuple"),
            pytest.param(None, None, id="none-allowed"),
        ],
    )
    def test_unwraps_or_passes(self, value: object, expected: object) -> None:
        assert coerce_str(value, "x", allow_none=True) == expected

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(("a", "b"), id="multi-element-tuple"),
            pytest.param(42, id="int"),
        ],
    )
    def test_type_errors(self, value: object) -> None:
        with pytest.raises(TypeError, match="x must be a string"):
            coerce_str(value, "x")

    def test_sequence_allowed_only_for_dict_lists(self) -> None:
        blocks = [{"type": "text", "text": "hi"}]
        assert coerce_str(blocks, "content", allow_types=(list,)) is blocks
        assert coerce_str([], "content", allow_types=(list,)) == []
        with pytest.raises(TypeError, match="content must be a string or a list of dicts"):
            coerce_str(["a", "b"], "content", allow_types=(list,))
        with pytest.raises(TypeError, match="content must be a string or a list of dicts"):
            coerce_str([1], "content", allow_types=(list,))


class TestCoerceTyped:
    def test_never_unwraps(self) -> None:
        with pytest.raises(TypeError, match="n must be"):
            coerce_typed((5,), "n", int)
