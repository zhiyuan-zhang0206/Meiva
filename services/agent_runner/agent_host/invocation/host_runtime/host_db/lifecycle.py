"""The `host_lifecycle` rows a host process writes about itself: start, heartbeat, orderly stop.

The host process is the table's only writer. A row with `stopped_at` NULL after its process is
gone is the evidence of a hard kill or power loss. The figures readers derive from the rows live
in `agent_host/lifecycle/host_lifecycle.py`.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from base.host.boundary.untyped import object_sequence
from base.log import logger
from services.agent_runner.agent_host.lifecycle.host_lifecycle import (
    HEARTBEAT_INTERVAL_S,
    LIFECYCLE_RETENTION,
    LifecycleRow,
    StopReason,
)

from .migrate import host_db_connection
from .usage_balances import format_utc_us


@dataclass(frozen=True, slots=True)
class HostLifecycleStore:
    """One process's row, keyed by the `boot_id` it was started with."""

    host_db: Path
    boot_id: str
    now: Callable[[], datetime]
    darwin: bool

    def start(self, *, pid: int, release: str) -> None:
        """Delete rows older than the retention and insert this process's row."""
        now = self.now()
        at = format_utc_us(now)
        with host_db_connection(self.host_db, darwin=self.darwin) as conn:
            _ = conn.execute(
                "DELETE FROM host_lifecycle WHERE started_at < ?",
                (format_utc_us(now - LIFECYCLE_RETENTION),),
            )
            _ = conn.execute(
                "INSERT INTO host_lifecycle (boot_id, pid, release, started_at, heartbeat_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (self.boot_id, pid, release, at, at),
            )

    def heartbeat(self) -> None:
        self._update("UPDATE host_lifecycle SET heartbeat_at = :at WHERE boot_id = :boot", None)

    def stop(self, reason: StopReason) -> None:
        self._update(
            "UPDATE host_lifecycle SET heartbeat_at = :at, stopped_at = :at, "
            "stop_reason = :reason WHERE boot_id = :boot",
            reason,
        )

    def _update(self, statement: str, reason: StopReason | None) -> None:
        values = {"at": format_utc_us(self.now()), "boot": self.boot_id}
        if reason is not None:
            values["reason"] = reason.value
        with host_db_connection(self.host_db, darwin=self.darwin) as conn:
            changed = conn.execute(statement, values).rowcount
        if changed != 1:
            raise LookupError(f"host_lifecycle has no row for boot {self.boot_id}")


async def run_heartbeat(
    store: HostLifecycleStore, stop: asyncio.Event, *, interval_s: float = HEARTBEAT_INTERVAL_S
) -> None:
    """Advance `heartbeat_at` every `interval_s` until `stop` is set.

    A failed write is logged and retried at the next beat: the heartbeat bounds how long a hard
    kill went unnoticed and must not end the host.
    """
    while True:
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), interval_s)
        if stop.is_set():
            return
        try:
            await asyncio.to_thread(store.heartbeat)
        except (sqlite3.Error, OSError):
            logger.opt(exception=True).warning("host_lifecycle heartbeat failed")


def read_lifecycle(host_db: Path, *, since: datetime) -> tuple[LifecycleRow, ...]:
    """Every row started at or after `since`, oldest first."""
    with host_db_connection(host_db, read_only=True) as conn:
        rows = object_sequence(
            conn.execute(
                "SELECT boot_id, pid, release, started_at, heartbeat_at, stopped_at, stop_reason "
                "FROM host_lifecycle WHERE started_at >= ? ORDER BY started_at",
                (format_utc_us(since),),
            ).fetchall()
        )
    return tuple(_row(row) for row in rows)


def _row(raw: object) -> LifecycleRow:
    match raw:
        case (
            str(boot_id),
            int(pid),
            str(release),
            str(started),
            str(heartbeat),
            str() | None as stopped,
            str() | None as reason,
        ):
            return LifecycleRow(
                boot_id=boot_id,
                pid=pid,
                release=release,
                started_at=datetime.fromisoformat(started),
                heartbeat_at=datetime.fromisoformat(heartbeat),
                stopped_at=None if stopped is None else datetime.fromisoformat(stopped),
                stop_reason=None if reason is None else StopReason(reason),
            )
        case _:
            raise TypeError(f"unexpected host_lifecycle row: {raw!r}")
