from __future__ import annotations

from dataclasses import replace

import pytest

from meiva_meta_harness.derived.memory_indexer.cli import MemoryIndexerInputs
from meiva_meta_harness.derived.memory_indexer.config import MemoryIndexerConfig


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("loop_interval_s", 0.0),
        ("retry_limit", -1),
    ],
)
def test_tuning_rejects_values_that_would_stall_or_skip_work(field: str, value: float) -> None:
    with pytest.raises(ValueError, match=field):
        _ = replace(MemoryIndexerConfig(), **{field: value})


def test_excluded_basenames_must_be_plain_file_names() -> None:
    for name in ("", "sub/index.md", "sub\\index.md"):
        with pytest.raises(ValueError, match="excluded_basenames"):
            MemoryIndexerConfig(excluded_basenames=(name,))


def test_inputs_keep_the_api_key_out_of_the_repr() -> None:
    inputs = MemoryIndexerInputs(
        embed_timeout_s=60.0,
        api_key="secret-value",
        search_uri="http://127.0.0.1:19531",
    )
    assert "secret-value" not in repr(inputs)
