# meiva:note
# The overlay keys that are columns of the agent's row (`harness`), read by one function: a
# missing key is None, a present key must name a `Harness` (an unknown value, a non-string or a null
# is refused, never defaulted), and the config fields come back without it.

from __future__ import annotations

import pytest

from base.api_contracts.runtime.agent.agent_contract import Harness
from meiva.support.model.overlay_columns import InvalidConfigOverlay, split_overlay_columns


def test_a_missing_key_is_none_and_the_fields_are_untouched() -> None:
    assert split_overlay_columns(None) == (None, {})
    assert split_overlay_columns({"llm_model": "m"}) == (None, {"llm_model": "m"})


def test_a_harness_name_is_taken_out_of_the_fields() -> None:
    columns = split_overlay_columns({"harness": Harness.CODEX.value, "llm_model": "m"})
    assert columns.harness is Harness.CODEX
    assert columns.fields == {"llm_model": "m"}


@pytest.mark.parametrize("bad", ["CODEX", 3])
def test_a_value_that_is_not_a_harness_is_refused(bad: object) -> None:
    with pytest.raises(InvalidConfigOverlay, match="overlay key 'harness'"):
        split_overlay_columns({"harness": bad})
