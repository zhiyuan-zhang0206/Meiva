"""StreamObserver (meiva_harness/agent/graph/_callbacks.py) unit tests.

Stream chunk shapes (after bind_tools with coerce_content_to_string=False):
- text_delta:    `content=[{"type":"text", "text":"...", "index":0}]`
- thinking_delta:`content=[{"type":"thinking", "thinking":"...", "index":0}]`
- signature_delta:`content=[{"type":"thinking", "signature":"...", "index":0}]` (skip)
- input_json_delta:`tool_call_chunks=[{"args":"...JSON frag...", "index":...}]`

Each tool call's code block_idx = <text/thinking block count> + <tool call appearance order> —
provider-agnostic, not trusting the chunk's raw index (gemini gives None). The per-block end
times the observer records are keyed by that block_idx, matching the committed snapshot rule.

Tests call `process_chunk(chunk, now)` + `finish()` and assert the measured facts.
"""

from datetime import UTC, datetime, timedelta

from langchain_core.messages import AIMessageChunk

from meiva.support.context.tests.agents import agent_uuid
from meiva.support.turn_progress import TurnProgress
from meiva_harness.agent.graph._callbacks import StreamObserver

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def _text_chunk(text: str, index: int = 0) -> AIMessageChunk:
    return AIMessageChunk(content=[{"type": "text", "text": text, "index": index}])


def _thinking_chunk(thinking: str, index: int = 0) -> AIMessageChunk:
    return AIMessageChunk(content=[{"type": "thinking", "thinking": thinking, "index": index}])


def _tool_args_chunk(args_frag: str, index: int = 1) -> AIMessageChunk:
    """input_json_delta shape; Anthropic arg-delta chunks for one tool call share an index."""
    return AIMessageChunk(
        content=[],
        tool_call_chunks=[{"name": None, "args": args_frag, "id": None, "index": index}],
    )


def _gemini_tool_chunk(args: str, call_id: str) -> AIMessageChunk:
    """gemini shape: one chunk gives full args, index=None, id distinguishes tool calls."""
    return AIMessageChunk(
        content=[],
        tool_call_chunks=[{"name": "execute_code", "args": args, "id": call_id, "index": None}],
    )


class _Ticks:
    """A wall clock that advances one second per read, so each block end is distinguishable."""

    def __init__(self) -> None:
        self.reads = 0

    def __call__(self) -> datetime:
        self.reads += 1
        return _EPOCH + timedelta(seconds=self.reads)


def _observer(
    agent_id: int = 42, *, clock: _Ticks | None = None, progress: TurnProgress | None = None
) -> StreamObserver:
    return StreamObserver(
        agent_uuid(agent_id), progress if progress is not None else TurnProgress(), now_utc=clock
    )


def _at(seconds: int) -> datetime:
    return _EPOCH + timedelta(seconds=seconds)


# meiva:note
# reasoning_ms_by_block[idx] = (last - first thinking token of that block) * 1000, measured off
# the arrival times the caller passes. Empty before any thinking streams.
def test_reasoning_ms_measures_first_to_last_thinking_token() -> None:
    observer = _observer()
    assert observer.reasoning_ms_by_block == {}

    observer.process_chunk(_thinking_chunk("a"), 100.0)
    observer.process_chunk(_thinking_chunk("b"), 100.5)
    observer.process_chunk(_thinking_chunk("c"), 108.2)
    assert observer.reasoning_ms_by_block == {0: 8200}


# meiva:note
# Every chunk is turn activity: the hosted stall guard reads the mark, so a long single-block
# stream is never read as "no progress".
def test_every_chunk_marks_turn_progress() -> None:
    progress = TurnProgress()
    observer = _observer(agent_id=7, progress=progress)
    assert progress.snapshot(agent_uuid(7)) is None
    observer.process_chunk(AIMessageChunk(content=""), 0.0)
    assert progress.snapshot(agent_uuid(7)) is not None


def test_block_end_times_close_when_the_next_block_starts_and_at_finish() -> None:
    clock = _Ticks()
    observer = _observer(clock=clock)
    observer.process_chunk(_thinking_chunk("a", index=0), 0.0)
    observer.process_chunk(_thinking_chunk("b", index=0), 0.0)
    assert observer.block_ended_at == {}
    observer.process_chunk(_text_chunk("answer", index=1), 0.0)
    assert observer.block_ended_at == {0: _at(1)}
    observer.finish()
    assert observer.block_ended_at == {0: _at(1), 1: _at(2)}


def test_anthropic_thinking_text_then_tool_offsets_code_block() -> None:
    """thinking@0, text@1, tool (raw index 2): code lands on block 2 = after both content blocks."""
    clock = _Ticks()
    observer = _observer(clock=clock)
    observer.process_chunk(_thinking_chunk("t", index=0), 0.0)
    observer.process_chunk(_text_chunk("x", index=1), 0.0)
    observer.process_chunk(_tool_args_chunk('{"code":"print(1)"}', index=2), 0.0)
    observer.finish()
    assert observer.block_ended_at == {0: _at(1), 1: _at(2), 2: _at(3)}


def test_gemini_multiple_tools_index_none_get_distinct_blocks() -> None:
    clock = _Ticks()
    observer = _observer(clock=clock)
    observer.process_chunk(_gemini_tool_chunk('{"code":"a"}', "call_a"), 0.0)
    observer.process_chunk(_gemini_tool_chunk('{"code":"b"}', "call_b"), 0.0)
    observer.finish()
    assert observer.block_ended_at == {0: _at(1), 1: _at(2)}
