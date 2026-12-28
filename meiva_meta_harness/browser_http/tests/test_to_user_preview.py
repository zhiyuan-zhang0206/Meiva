from __future__ import annotations

import itertools
import re

import pytest

from meiva_meta_harness.browser_http.notification_wire import MAX_NOTIFICATION_BODY_LENGTH
from meiva_meta_harness.domain.to_user.delivery.preview import PREVIEW_LIMIT, unread_preview


def test_the_preview_counts_code_points_and_stays_in_the_notification_limit() -> None:
    assert PREVIEW_LIMIT <= MAX_NOTIFICATION_BODY_LENGTH
    preview = unread_preview("🚀" * 500)
    assert len(preview) == PREVIEW_LIMIT
    assert preview.endswith("…")
    assert len(preview.encode("utf-16-le")) // 2 > PREVIEW_LIMIT


# What counts as a link, said without regard to cost.
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def test_links_keep_their_text_wherever_the_plain_pattern_finds_one() -> None:
    for size in range(1, 8):
        for chosen in itertools.product("[]()!a", repeat=size):
            written = "".join(chosen)
            assert unread_preview(written) == _LINK.sub(r"\1", written), written


@pytest.mark.parametrize(
    ("content", "opening"),
    [
        ("[" * 60_000, "[[["),
        ("![" * 30_000, "![!["),
        ("[](" * 20_000, "[]([]("),
        ("[" * 60_000 + "](x) end", "[[["),
        ("[a](b) " * 10_000, "a a a"),
    ],
    ids=["open", "open images", "open targets", "one long label", "links"],
)
def test_a_long_message_of_brackets_has_a_preview(content: str, opening: str) -> None:
    """Quadratic scans of the first three held the event loop for up to 6 seconds."""
    preview = unread_preview(content)
    assert preview.startswith(opening) and len(preview) <= PREVIEW_LIMIT
