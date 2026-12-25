"""Unit tests for `sanitize_thinking_blocks` — repair for the DeepSeek drift.

DeepSeek's anthropic-compatible endpoint intermittently misses the thinking_delta SSE event
(only sends signature_delta + content_block_stop), so chunk accumulation yields
`{"type": "thinking", "signature": "...", "index": 0}` with no `thinking` key.
Sending that key-missing shape back next turn 400s ("missing field `thinking`");
the filled `thinking=""` shape round-trips (probed against the live
endpoint: 200).

The old fail-fast guard aborted the whole turn (raise → non-stream fallback →
doubled ~100K-token re-request) over a permanent protocol quirk (~2% of deepseek
turns, per the cluster-log sweep). The sanitizer repairs the block in
place: the turn keeps its text/tool blocks, and the WARNING keeps the drift
rate observable.
"""

from __future__ import annotations

from langchain_core.messages import AIMessage

from meiva_harness.agent.graph.llm_stream.chunk import sanitize_thinking_blocks

_ANTHROPIC_META = {"model_provider": "anthropic", "stop_reason": "end_turn"}


def test_sanitize_fills_missing_thinking_and_preserves_signature() -> None:
    """Signature-only thinking block (the drift shape) → `thinking` filled with "",
    signature + index + sibling blocks preserved, no raise — the repaired message is the
    round-trip-verified shape that must enter state.messages."""
    msg = AIMessage(
        content=[
            {
                "type": "thinking",
                # missing 'thinking' field, but signature_delta was sent
                "signature": "sig-orphan-167",
                "index": 0,
            },
            {"type": "tool_use", "id": "call_1", "name": "execute_code", "input": {}, "index": 1},
        ],
        response_metadata=_ANTHROPIC_META,
    )
    sanitize_thinking_blocks(msg)  # does not raise
    block = msg.content[0]
    assert isinstance(block, dict)
    assert block["thinking"] == ""
    assert block["signature"] == "sig-orphan-167"
    assert block["index"] == 0
    # sibling tool_use block untouched
    assert msg.content[1] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "execute_code",
        "input": {},
        "index": 1,
    }


def test_sanitize_repairs_every_incomplete_block() -> None:
    """Every thinking block missing the field is repaired (loop does not stop at the
    first): block[1] keeps its text, block[2] gets filled."""
    msg = AIMessage(
        content=[
            {"type": "text", "text": "intro"},  # non-thinking: skipped, loop continues
            {"type": "thinking", "thinking": "ok block", "signature": "sig-a", "index": 1},
            {"type": "thinking", "signature": "sig-b", "index": 2},  # missing thinking
        ],
        response_metadata=_ANTHROPIC_META,
    )
    sanitize_thinking_blocks(msg)
    ok_block, repaired = msg.content[1], msg.content[2]
    assert isinstance(ok_block, dict) and isinstance(repaired, dict)
    assert ok_block["thinking"] == "ok block"
    assert repaired["thinking"] == ""
    assert repaired["signature"] == "sig-b"


def test_sanitize_skips_non_anthropic_provider() -> None:
    """Non-anthropic provider content is not the Anthropic thinking-block schema — the
    guard must not judge (or mutate) it."""
    msg = AIMessage(
        content=[{"type": "thinking", "signature": "abc"}],  # missing 'thinking' key
        response_metadata={"model_provider": "google_genai", "finish_reason": "STOP"},
    )
    sanitize_thinking_blocks(msg)
    # untouched — still no 'thinking' key
    block = msg.content[0]
    assert isinstance(block, dict)
    assert "thinking" not in block
