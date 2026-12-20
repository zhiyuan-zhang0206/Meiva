from __future__ import annotations

from typing import Any

import pytest

from meiva.support.indexer_launch import MemoryIndexerInputs
from meiva_harness.derived.memory_indexer.config import MemoryIndexerConfig


def test_tuning_defaults_are_the_production_values() -> None:
    tuning = MemoryIndexerConfig()
    assert (
        tuning.loop_interval_s,
        tuning.patrol_interval_s,
        tuning.retry_backoff_s,
        tuning.retry_limit,
        tuning.excluded_basenames,
        tuning.reconcile_chunk_paths,
        tuning.batch_size,
    ) == (1.0, 900.0, 60.0, 3, ("MEMORY.md", "index.md"), 64, 32)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("loop_interval_s", 0.0),
        ("loop_interval_s", -1.0),
        ("patrol_interval_s", 0.0),
        ("patrol_interval_s", -1.0),
        ("retry_backoff_s", 0.0),
        ("retry_backoff_s", -1.0),
        ("retry_limit", -1),
        ("reconcile_chunk_paths", 0),
        ("batch_size", 0),
        ("batch_size", -1),
    ],
)
def test_tuning_rejects_values_that_would_stall_or_skip_work(field: str, value: float) -> None:
    overrides: dict[str, Any] = {field: value}
    with pytest.raises(ValueError, match=field):
        MemoryIndexerConfig(**overrides)


def test_excluded_basenames_must_be_plain_file_names() -> None:
    for name in ("", "sub/index.md", "sub\\index.md"):
        with pytest.raises(ValueError, match="excluded_basenames"):
            MemoryIndexerConfig(excluded_basenames=(name,))


def test_inputs_keep_the_api_key_out_of_the_repr() -> None:
    inputs = MemoryIndexerInputs(
        embedding_name="gemini",
        embed_timeout_s=60.0,
        api_key="secret-value",
        backend_name="numpy",
        search_uri="http://127.0.0.1:19531",
    )
    assert "secret-value" not in repr(inputs)
