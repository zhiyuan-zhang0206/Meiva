from __future__ import annotations

from meiva_meta_harness.browser_http.notification_wire import MAX_NOTIFICATION_BODY_LENGTH
from meiva_meta_harness.domain.to_user.delivery.preview import PREVIEW_LIMIT, unread_preview


def test_the_preview_counts_code_points_and_stays_in_the_notification_limit() -> None:
    assert PREVIEW_LIMIT <= MAX_NOTIFICATION_BODY_LENGTH
    preview = unread_preview("🚀" * 500)
    assert len(preview) == PREVIEW_LIMIT
    assert preview.endswith("…")
    assert len(preview.encode("utf-16-le")) // 2 > PREVIEW_LIMIT
