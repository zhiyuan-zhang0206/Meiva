from __future__ import annotations

from meiva_meta_harness.browser_http.notification_wire import MAX_NOTIFICATION_BODY_LENGTH
from meiva_meta_harness.domain.to_user.delivery.preview import PREVIEW_LIMIT, unread_preview


def test_the_preview_drops_the_visibility_prefix_and_markdown_noise() -> None:
    text = "## Done\n\n- **Built** the [report](https://x.test/r)\n- `ok`"
    assert unread_preview(text) == "Done Built the report ok"


def test_the_preview_is_cut_at_the_limit_with_an_ellipsis() -> None:
    preview = unread_preview("word " * 100)
    assert len(preview) == PREVIEW_LIMIT
    assert preview.endswith("…")
    assert unread_preview("short") == "short"


def test_the_preview_counts_code_points_and_stays_in_the_notification_limit() -> None:
    assert PREVIEW_LIMIT <= MAX_NOTIFICATION_BODY_LENGTH
    preview = unread_preview("🚀" * 500)
    assert len(preview) == PREVIEW_LIMIT
    assert preview.endswith("…")
    assert len(preview.encode("utf-16-le")) // 2 > PREVIEW_LIMIT
