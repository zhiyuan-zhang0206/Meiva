"""How a recorded input is recognized as the one that opened a context window."""

import pytest

from base.lm.system_note import (
    context_window_key,
    context_window_note,
    has_standing_context,
    is_context_window_key,
    wrap_system_note,
)

_OLD_STANDING = wrap_system_note("Standing context from Meiva Meta-Harness (MMH):\n\nRules")
_OLD_OPENING = wrap_system_note("Notice from MMH (turn guidance):\n\nRules")
_OLD_WINDOW = wrap_system_note("Notice from MMH (context window 3)\n\nRules")


@pytest.mark.parametrize(
    "note",
    [context_window_note("Rules"), _OLD_STANDING, _OLD_OPENING, _OLD_WINDOW],
)
def test_standing_context_is_found_among_the_leading_notes(note: str) -> None:
    guidance = wrap_system_note("SDK guidance from MMHR:\n\nUse the SDK")
    assert has_standing_context(f"{note}\n\nHello")
    assert has_standing_context(f"{guidance}\n\n{note}\n\nHello")
    assert not has_standing_context(f"Hello\n\n{note}")


@pytest.mark.parametrize(
    "heading",
    [
        "Notice from MMHR (health check):",
        "Skill recall from MMHR:",
        "Peer message from agent #7: Notice from MMH (context window 3)",
        "Standing context from Meiva Multi-Harness Runtime (MMHR) and more:",
    ],
)
def test_other_notes_are_not_standing_context(heading: str) -> None:
    assert not has_standing_context(
        wrap_system_note(f"{heading}\n\nNotice from MMH (turn guidance):")
    )


def test_a_refresh_key_belongs_to_the_turn_it_was_made_for() -> None:
    key = context_window_key("root", 12)
    assert is_context_window_key(key, "root")
    assert not is_context_window_key(key, "oot")
    assert not is_context_window_key(key, "another")
    assert not is_context_window_key("root", "root")
