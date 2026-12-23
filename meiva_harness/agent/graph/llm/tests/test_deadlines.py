from __future__ import annotations

from meiva_harness.agent.graph.llm_stream.deadlines import (
    ChunkWait,
    StreamBounds,
    next_chunk_wait,
)

_BOUNDS = StreamBounds(ttft_seconds=30.0, inter_chunk_seconds=10.0, total_seconds=100.0)


def test_the_remaining_total_bounds_the_wait_once_it_is_shorter_than_the_stage() -> None:
    assert next_chunk_wait(_BOUNDS, 3, 95.0) == ChunkWait(5.0, True)
    assert next_chunk_wait(_BOUNDS, 3, 90.0) == ChunkWait(10.0, True)
    assert next_chunk_wait(_BOUNDS, 3, 89.9) == ChunkWait(10.0, False)
