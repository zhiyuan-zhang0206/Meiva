"""What a claude model is sent of a history: no foreign thinking, no oversized image."""

from __future__ import annotations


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
