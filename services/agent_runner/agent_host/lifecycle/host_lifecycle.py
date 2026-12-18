"""The facts of one Agent Host process lifetime and what a window of them adds up to.

Each host process start writes one `host_lifecycle` row in `state/host.db`
(`host_runtime/host_db/lifecycle.py`). This module holds the row, the stop reason a process
records at its end and the restart and downtime figures a reader derives from the rows.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final

LIFECYCLE_RETENTION: Final[timedelta] = timedelta(days=90)
HEARTBEAT_INTERVAL_S: Final[float] = 60.0
UNKNOWN_RELEASE: Final[str] = "unknown"


class StopReason(StrEnum):
    """How a host process ended in order. A hard kill or power loss records nothing."""

    QUIESCED = "quiesced"
    SIGNAL = "signal"
    FATAL = "fatal"


def stop_reason(exit_code: int, *, quiesced: bool | None) -> StopReason:
    """The reason for an orderly end: serving failed, or a signal arrived with or without a
    quiesce before it. `quiesced` is None only when serving raised, which exits 1."""
    if exit_code != 0:
        return StopReason.FATAL
    if quiesced is None:
        raise ValueError("a host that served to its end reports whether a quiesce preceded it")
    return StopReason.QUIESCED if quiesced else StopReason.SIGNAL


def release_of(source_root: Path, commit: str | None) -> str:
    """`rel-...` for a host running from `releases/<release_id>`, else the loaded commit.

    A reader joins a lifecycle row to its cutover record (`state/deploy-runs/cutover-<release>.json`)
    by this value. A checkout whose commit could not be read records `unknown`.
    """
    if source_root.parent.name == "releases":
        return source_root.name
    return commit if commit is not None else UNKNOWN_RELEASE


@dataclass(frozen=True, slots=True)
class LifecycleRow:
    boot_id: str
    pid: int
    release: str
    started_at: datetime
    heartbeat_at: datetime
    stopped_at: datetime | None
    stop_reason: StopReason | None

    def __post_init__(self) -> None:
        if (self.stopped_at is None) != (self.stop_reason is None):
            raise ValueError(f"lifecycle row {self.boot_id}: stopped_at and stop_reason pair up")
        for moment in (self.started_at, self.heartbeat_at, self.stopped_at):
            if moment is not None and moment.tzinfo is None:
                raise ValueError(f"lifecycle row {self.boot_id}: timestamps are timezone-aware")


@dataclass(frozen=True, slots=True)
class LifecycleSummary:
    restarts: int
    unplanned: int
    downtime: timedelta


def summarize_lifecycle(
    rows: Sequence[LifecycleRow], *, window_start: datetime, window_end: datetime
) -> LifecycleSummary:
    """Restarts, unplanned restarts and downtime of the starts in `[window_start, window_end)`.

    Pass the row before the window too: a start's predecessor decides whether it was unplanned
    (the predecessor recorded no stop, or a stop other than `quiesced`) and where its downtime
    began (the predecessor's stop, else its last heartbeat). A start with no predecessor counts as
    a restart with no known downtime.
    """
    ordered = sorted(rows, key=lambda row: row.started_at)
    restarts = unplanned = 0
    downtime = timedelta(0)
    previous: LifecycleRow | None = None
    for row in ordered:
        if window_start <= row.started_at < window_end:
            restarts += 1
            if previous is not None:
                if previous.stop_reason is not StopReason.QUIESCED:
                    unplanned += 1
                down_from = (
                    previous.heartbeat_at if previous.stopped_at is None else previous.stopped_at
                )
                downtime += max(row.started_at - down_from, timedelta(0))
        previous = row
    return LifecycleSummary(restarts=restarts, unplanned=unplanned, downtime=downtime)
