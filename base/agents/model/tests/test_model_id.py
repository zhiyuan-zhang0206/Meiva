from __future__ import annotations

import pytest

from base.agents.model.model_id import normalize_model_id


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("claude-fable-5-2[1m]", "claude-fable-5-2"),
        ("claude-fable-5-2[1M]", "claude-fable-5-2"),
        (" claude-fable-5-2 ", "claude-fable-5-2"),
        ("claude-fable-5-2", "claude-fable-5-2"),
        ("gpt-6.1-sol", "gpt-6.1-sol"),
    ],
)
def test_normalize_model_id_drops_the_context_window_selector(raw: str, canonical: str) -> None:
    assert normalize_model_id(raw) == canonical
