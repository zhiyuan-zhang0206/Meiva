from __future__ import annotations

import pytest

from base.agents.messages.reply_intent import (
    DISPLAY_TO_USER,
    HIDE_FROM_USER,
    REPLY_VISIBILITY_RULE,
    normalize_last_message_text,
    parse_reply_visibility,
    resolve_agent_reply,
)


def test_the_visibility_rule_names_both_markers() -> None:
    assert DISPLAY_TO_USER in REPLY_VISIBILITY_RULE
    assert HIDE_FROM_USER in REPLY_VISIBILITY_RULE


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
        ("MEIVA_DISPLAY_TO_USER\n  Indented.", ("  Indented.", True)),
        ("MEIVA_DISPLAY_TO_USER  \nShipped.", ("Shipped.", True)),
        ("MEIVA_DISPLAY_TO_USER\n\nParagraph.", ("\nParagraph.", True)),
        ("MEIVA_HIDE_FROM_USER Waiting for verification.", ("Waiting for verification.", False)),
        ("MEIVA_DISPLAY_TO_USER   Shipped.", ("Shipped.", True)),
        ("MEIVA_DISPLAY_TO_USER\t\tShipped.", ("Shipped.", True)),
        ("MEIVA_DISPLAY_TO_USER\u4f60\u597d", ("\u4f60\u597d", True)),
        ("MEIVA_HIDE_FROM_USERWaiting...", ("Waiting...", False)),
        ("  \nMEIVA_DISPLAY_TO_USER Shipped.", ("Shipped.", True)),
        ("  MEIVA_HIDE_FROM_USER\tWork log.", ("Work log.", False)),
        ("MEIVA_DISPLAY_TO_USER", ("", False)),
        ("MEIVA_HIDE_FROM_USER", ("", False)),
        ("MEIVA_HIDE_FROM_USER   ", ("", False)),
        ("MEIVA_HIDE_FROM_USER\r", ("", False)),
        ("MEIVA_HIDE_FROM_USER\r\n  ", ("", False)),
        ("MEIVA_DISPLAY_TO_USER\n   ", ("", False)),
        ("MEIVA_H", ("", False)),
        ("  MEIVA_H", ("", False)),
        ("**MEIVA_DISPLAY_TO_USER**\nShipped.", ("**MEIVA_DISPLAY_TO_USER**\nShipped.", False)),
        ("Missing header.", ("Missing header.", False)),
    ],
)
@pytest.mark.parametrize("non_human_wake", [False, True])
def test_explicit_visibility_routes_relaxed_prefix_forms(
    text: str, expected: tuple[str, bool], non_human_wake: bool
) -> None:
    assert (
        resolve_agent_reply(text, non_human_wake=non_human_wake, explicit_visibility=True)
        == expected
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MEIVA_DISPLAY_TO_USER\nShipped.", ("Shipped.", True)),
        ("MEIVA_HIDE_FROM_USER\r\nWork log.", ("Work log.", False)),
        ("MEIVA_HIDE_FROM_USER Waiting for verification.", ("Waiting for verification.", False)),
        ("MEIVA_DISPLAY_TO_USER\tShipped.", ("Shipped.", True)),
        ("MEIVA_DISPLAY_TO_USER\u4f60\u597d", ("\u4f60\u597d", True)),
        ("MEIVA_HIDE_FROM_USERWaiting...", ("Waiting...", False)),
        ("  MEIVA_DISPLAY_TO_USER\nShipped.", ("Shipped.", True)),
        ("MEIVA_DISPLAY_TO_USER", ("", False)),
        ("MEIVA_HIDE_FROM_USER", ("", False)),
        ("MEIVA_HIDE_FROM_USER   ", ("", False)),
        ("MEIVA_HIDE_FROM_USER\r\n  ", ("", False)),
        ("MEIVA_DISPLAY_TO_USER\n   ", ("", False)),
    ],
)
def test_parse_reply_visibility_accepts_relaxed_prefix_forms(
    text: str, expected: tuple[str, bool]
) -> None:
    assert parse_reply_visibility(text) == expected


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize(
    ("mode", "text", "visible", "body"),
    [
        ("naive", "ordinary answer", True, "ordinary answer"),
        ("naive", "MEIVA_H", True, "MEIVA_H"),
        ("naive", "MEIVA_HIDE_FROM_USER\nverbatim", True, "MEIVA_HIDE_FROM_USER\nverbatim"),
        ("prefix", "ordinary answer", False, "ordinary answer"),
        ("prefix", "MEIVA_DISPLAY_TO_USER\nanswer", True, "answer"),
        ("prefix", "MEIVA_HIDE_FROM_USER waiting", False, "waiting"),
        ("prefix", "MEIVA_DISPLAY_TO_USER\u4f60\u597d", True, "\u4f60\u597d"),
        ("prefix", "MEIVA_HIDE_FROM_USER", False, ""),
    ],
)
def test_delivery_mode_overrides_wake_and_explicit_visibility(
    mode: str, text: str, visible: bool, body: str, background: bool
) -> None:
    assert resolve_agent_reply(
        text, non_human_wake=background, explicit_visibility=True, delivery_mode=mode
    ) == (body, visible)


@pytest.mark.parametrize("mode", ["typo", "sdk"])
def test_unknown_delivery_mode_fails_at_boundary(mode: str) -> None:
    with pytest.raises(ValueError):
        resolve_agent_reply("answer", non_human_wake=False, delivery_mode=mode)


@pytest.mark.parametrize("text", ["MEIVA_H", "  MEIVA_DIS", "MEIVA_DISPLAY_TO_USE"])
def test_incomplete_visibility_marker_is_still_invalid(text: str) -> None:
    assert parse_reply_visibility(text) is None
    assert resolve_agent_reply(text, non_human_wake=False, delivery_mode="prefix") == ("", False)
    assert resolve_agent_reply(text, non_human_wake=False) == (text, True)
