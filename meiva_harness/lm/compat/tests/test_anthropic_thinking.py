"""meiva_harness/lm/compat/anthropic_thinking.py — ThinkingTokensChatAnthropic preserves thinking_tokens.

Verifies that the _make_message_chunk_from_anthropic_event override captures
output_tokens_details.thinking_tokens from the message_delta stream event
and adds it to usage_metadata.output_token_details.reasoning.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from langchain_core.messages import AIMessageChunk, UsageMetadata

from meiva_harness.lm.compat.anthropic_thinking import retain_usage_details


def _message_delta_event(*, thinking_tokens: int) -> MagicMock:
    """Build a mock message_delta event carrying thinking_tokens."""
    event = MagicMock()
    event.type = "message_delta"
    output_details = MagicMock()
    output_details.thinking_tokens = thinking_tokens
    event.usage.output_tokens_details = output_details
    return event


def test_message_delta_with_thinking_tokens_sets_reasoning():
    """A message_delta event with thinking_tokens > 0 populates
    output_token_details.reasoning on the returned chunk."""
    event = _message_delta_event(thinking_tokens=1234)
    msg = AIMessageChunk(
        content=[],
        usage_metadata=UsageMetadata(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
        ),
    )
    retained = retain_usage_details(msg, event)
    assert retained is msg and msg.usage_metadata is not None

    details = msg.usage_metadata.get("output_token_details") or {}
    assert details.get("reasoning") == 1234


def test_sanitize_anthropic_messages_drops_foreign_thinking() -> None:
    from langchain_core.messages import AIMessage, HumanMessage

    from meiva_harness.lm.compat.anthropic_thinking import sanitize_anthropic_messages

    uuid_sig = "00000000-0000-4000-9000-00000000f014"
    real_sig = (
        "CAQS6QQKEAgTGAI4AUIIdGhpbmtpbmcSDEWCdz8HUZep1rKU9BoMqtEwVUMVL2tBarjsIjAWV9dPQQiZOhou"
    )

    messages = [
        HumanMessage(content="Hello"),
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "deepseek thinking", "signature": uuid_sig},
                {"type": "text", "text": "hello from deepseek"},
            ]
        ),
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "claude thinking", "signature": real_sig},
                {"type": "text", "text": "hello from claude"},
            ]
        ),
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "only thinking", "signature": uuid_sig},
            ]
        ),
    ]

    sanitized = sanitize_anthropic_messages(messages)
    assert len(sanitized) == 4
    assert sanitized[1].content == [{"type": "text", "text": "hello from deepseek"}]
    assert sanitized[2].content == [
        {"type": "thinking", "thinking": "claude thinking", "signature": real_sig},
        {"type": "text", "text": "hello from claude"},
    ]
    assert sanitized[3].content == [{"type": "text", "text": ""}]


def test_sanitize_anthropic_messages_caps_images_however_many_there_are() -> None:
    from langchain_core.messages import HumanMessage

    from meiva_harness.lm.compat.anthropic_thinking import sanitize_anthropic_messages

    data_uri = "data:image/png;base64,large_fake_data"

    def mock_downscaler(url: str, max_px: int) -> str:
        assert max_px == 3000
        return "data:image/png;base64,downscaled_data"

    message = HumanMessage(content=[{"type": "image_url", "image_url": {"url": data_uri}}])
    for history in ([message], [message, message]):
        for sent in sanitize_anthropic_messages(history, image_downscaler=mock_downscaler):
            content = sent.content
            assert isinstance(content, list) and isinstance(content[0], dict)
            assert content[0]["image_url"]["url"] == "data:image/png;base64,downscaled_data"
    assert message.content == [{"type": "image_url", "image_url": {"url": data_uri}}]
