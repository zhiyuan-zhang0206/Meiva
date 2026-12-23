from __future__ import annotations

import pytest

from base.agents.messages.reply_intent import (
    normalize_last_message_text,
    parse_reply_visibility,
    resolve_agent_reply,
)


def test_resolve_agent_reply_polarity_matrix() -> None:
    assert resolve_agent_reply("Direct answer.", non_human_wake=False) == ("Direct answer.", True)
    assert resolve_agent_reply("Worker #42 finished.", non_human_wake=True) == (
        "Worker #42 finished.",
        False,
    )


def test_normalize_last_message_text_strips_the_marker_and_drops_a_bare_one() -> None:
    assert normalize_last_message_text("Plain text") == "Plain text"
    assert normalize_last_message_text("MEIVA_DISPLAY_TO_USER\nShipped.") == "Shipped."
    assert normalize_last_message_text("MEIVA_HIDE_FROM_USER Waiting...") == "Waiting..."
    assert normalize_last_message_text("MEIVA_DISPLAY_TO_USER\u4f60\u597d") == "\u4f60\u597d"
    assert normalize_last_message_text("MEIVA_HIDE_FROM_USER") == ""
    assert normalize_last_message_text("MEIVA_HIDE_FROM_USER   \r\n  ") == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MEIVA_DISPLAY_TO_USER\nShipped.", ("Shipped.", True)),
        ("MEIVA_HIDE_FROM_USER\r\nWork log.", ("Work log.", False)),
        ("MEIVA_DISPLAY_TO_USER\u4f60\u597d", ("\u4f60\u597d", True)),
        ("  \nMEIVA_DISPLAY_TO_USER Shipped.", ("Shipped.", True)),
        ("MEIVA_DISPLAY_TO_USER\n   ", ("", False)),
        ("MEIVA_H", ("", False)),
        ("**MEIVA_DISPLAY_TO_USER**\nShipped.", ("**MEIVA_DISPLAY_TO_USER**\nShipped.", False)),
        ("Missing header.", ("Missing header.", False)),
    ],
)
def test_explicit_visibility_routes_relaxed_prefix_forms(
    text: str, expected: tuple[str, bool]
) -> None:
    assert resolve_agent_reply(text, non_human_wake=True, explicit_visibility=True) == expected


@pytest.mark.parametrize(
    ("mode", "text", "visible", "body"),
    [
        ("naive", "MEIVA_HIDE_FROM_USER\nverbatim", True, "MEIVA_HIDE_FROM_USER\nverbatim"),
        ("prefix", "ordinary answer", False, "ordinary answer"),
        ("prefix", "MEIVA_DISPLAY_TO_USER\nanswer", True, "answer"),
    ],
)
def test_delivery_mode_overrides_wake_and_explicit_visibility(
    mode: str, text: str, visible: bool, body: str
) -> None:
    assert resolve_agent_reply(
        text, non_human_wake=True, explicit_visibility=True, delivery_mode=mode
    ) == (body, visible)


def test_unknown_delivery_mode_fails_at_boundary() -> None:
    with pytest.raises(ValueError):
        resolve_agent_reply("answer", non_human_wake=False, delivery_mode="typo")


def test_incomplete_visibility_marker_is_still_invalid() -> None:
    assert parse_reply_visibility("MEIVA_H") is None
    assert resolve_agent_reply("MEIVA_H", non_human_wake=False, delivery_mode="prefix") == (
        "",
        False,
    )
    assert resolve_agent_reply("MEIVA_H", non_human_wake=False) == ("MEIVA_H", True)
