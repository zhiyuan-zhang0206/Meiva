# meiva:link meiva_harness/agent/docs/process-lifecycle/process-lifecycle.md

from pathlib import Path

from base.api_contracts.conversation.ask_user_port import AskUser
from base.log import logger

from .permission_notice import permission_notice


async def notify_desktop_permissions_at_startup(home: Path, *, ask: AskUser) -> None:
    from base.host.converge.accessibility import AccessibilityStatus
    from base.host.converge.accessibility import (
        status_file_path as accessibility_status_file_path,
    )
    from base.host.converge.screen_capture import ScreenCaptureStatus
    from base.host.converge.screen_capture import (
        status_file_path as screen_capture_status_file_path,
    )

    claimed: list[tuple[Path, Path, ScreenCaptureStatus | AccessibilityStatus]] = []
    for status_path, status_type in (
        (screen_capture_status_file_path(home), ScreenCaptureStatus),
        (accessibility_status_file_path(home), AccessibilityStatus),
    ):
        processing_path = status_path.with_suffix(".processing")
        try:
            _ = status_path.rename(processing_path)
        except FileNotFoundError:
            continue
        status = status_type.from_file(processing_path)
        if status is None or status.available:
            processing_path.unlink(missing_ok=True)
            continue
        claimed.append((status_path, processing_path, status))

    if not claimed:
        return

    notice = permission_notice([(status.headline, status.diagnostic) for _, _, status in claimed])

    try:
        _ = ask([{"title": notice.title, "content": notice.content}])
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to post desktop permissions notification",
            event="screen_capture_notify_failed",
        )
        for status_path, processing_path, _ in claimed:
            _ = processing_path.rename(status_path)
        return
    for _, processing_path, _ in claimed:
        processing_path.unlink(missing_ok=True)
