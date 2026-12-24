"""meiva_harness/lm/reasoning.py — provider reasoning normalization.

`to_canonical_reasoning` folds every provider's reasoning block to the canonical
`{"type":"thinking","thinking":...}` shape so downstream consumers (streaming
fan-out, timeline, eval extractor) never branch on provider. Block shapes here
are captured from real provider astream output:
- anthropic / gemini: `{"type":"thinking","thinking":"..."}`
- openai Responses API: `{"type":"reasoning","summary":[{"type":"summary_text","text":"..."}]}`
"""

from __future__ import annotations

from typing import cast

import pytest
from langchain_core.messages import AIMessage, UsageMetadata

from meiva_harness.lm.reasoning import (
    reasoning_tokens,
    to_canonical_reasoning,
)


def test_openai_reasoning_block_folds_to_thinking():
    """openai `reasoning` block → `thinking`; visible text from summary[].text,
    index preserved (the content-block offset that places code items must not
    shift)."""
    out = to_canonical_reasoning(
        [
            {
                "type": "reasoning",
                "id": "rs_abc",
                "summary": [{"index": 0, "type": "summary_text", "text": "I weigh the options."}],
                "index": 0,
            }
        ]
    )
    assert out == [{"type": "thinking", "thinking": "I weigh the options.", "index": 0}]


def test_openai_reasoning_multiple_summary_parts_joined():
    """A long reasoning summary streams as several summary_text parts — joined
    in order into one thinking block."""
    out = to_canonical_reasoning(
        [
            {
                "type": "reasoning",
                "summary": [
                    {"index": 0, "type": "summary_text", "text": "First part. "},
                    {"index": 1, "type": "summary_text", "text": "Second part."},
                ],
                "index": 2,
            }
        ]
    )
    assert out == [{"type": "thinking", "thinking": "First part. Second part.", "index": 2}]


def test_anthropic_thinking_block_passthrough():
    """anthropic/gemini already emit the canonical shape — left untouched."""
    block = {"type": "thinking", "thinking": "native thought", "index": 0}
    assert to_canonical_reasoning([block]) == [block]


def test_input_not_mutated():
    """Stored state must stay provider-native (openai 400s on the next turn if
    its reasoning item is rewritten) — normalization returns a new list and
    never mutates the input blocks."""
    original = [{"type": "reasoning", "summary": [{"text": "keep native"}], "index": 0}]
    snapshot = [dict(b) for b in original]
    to_canonical_reasoning(original)
    assert original == snapshot


# ── reasoning_tokens ──


@pytest.mark.parametrize(
    ("details", "content", "expected"),
    [
        ({"reasoning": 42}, "", 42),
        ({"reasoning_tokens": 43}, "", 43),
        # Without a count, a third of the visible characters.
        ({}, [{"type": "thinking", "thinking": "This is a thought."}], 18 // 3),
        ({}, [{"type": "reasoning", "summary": [{"text": "Chain of thought."}]}], 17 // 3),
    ],
)
def test_reasoning_tokens_are_the_reported_count_or_an_estimate(
    details: dict[str, int], content: str | list[str | dict[str, object]], expected: int
) -> None:
    usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
    message = AIMessage(
        content=content,
        usage_metadata=cast(UsageMetadata, {**usage, "output_token_details": details}),
    )
    assert reasoning_tokens(message) == expected


def test_a_message_without_usage_has_no_reasoning_tokens() -> None:
    assert reasoning_tokens(AIMessage(content=[{"type": "thinking", "thinking": "x"}])) == 0
