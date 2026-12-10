# meiva:link base/daemon/docs/daemon.md

from base.db.scan import KeysetScan
from base.telemetry.emitter import emit


def report_scan[Key](queue: str, scan: KeysetScan[Key], *, now: float) -> None:
    if now < scan.next_report_at:
        return
    scan.next_report_at = now + 60
    emit(
        "telemetry",
        "retryable_scan",
        attributes={
            "queue": queue,
            "oldest_pending_age_seconds": scan.oldest_pending_age_seconds,
            "skipped": scan.skipped,
        },
    )
    scan.skipped = 0
