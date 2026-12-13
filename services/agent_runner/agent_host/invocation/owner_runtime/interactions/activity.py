# meiva:link gateway/docs/entry-points.md

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.api_contracts.status import (
    LiveOwnerUsage,
    OwnerTurnActivity,
    OwnerUsageRequest,
    OwnerUsageWindow,
)
from base.db.sqlite.write import WriteConnectionRejectedError, read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from base.host.private_storage import open_private_file
from base.log import logger
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnRecord,
)

OWNER_ACTIVITY_PATH = "/owner-local/usage"
_TIMEOUT_S = 0.25
_RETENTION = timedelta(days=30)
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS turn_activity (
        agent TEXT NOT NULL,
        operation TEXT NOT NULL,
        status TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        PRIMARY KEY (agent, operation, status)
    ) STRICT, WITHOUT ROWID
"""
_WINDOW = """
    SELECT COUNT(DISTINCT agent),
        COUNT(*) FILTER (WHERE status = 'running'),
        COUNT(*) FILTER (WHERE status = 'completed'),
        COUNT(*) FILTER (WHERE status = 'failed'),
        COUNT(*) FILTER (WHERE status = 'reconciliation_required')
    FROM turn_activity WHERE observed_at >= ? AND observed_at <= ?
"""


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(slots=True)
class LocalOwnerActivity:
    database: Path
    node: str
    darwin: bool
    clock: Callable[[], datetime]
    _available: bool = field(default=False, init=False)

    def initialize(self) -> None:
        try:
            self._initialize()
        except (OSError, SQLiteError, WriteConnectionRejectedError):
            logger.warning("Owner activity index is unavailable")
        else:
            self._available = True

    def _initialize(self) -> None:
        os.close(open_private_file(str(self.database), os.O_RDWR | os.O_CREAT))
        now = self.clock()
        with write_transaction(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
            _ = conn.execute(_SCHEMA)
            _ = conn.execute(
                "CREATE INDEX IF NOT EXISTS turn_activity_window ON turn_activity (observed_at)"
            )
            _ = conn.execute("""
                CREATE TABLE IF NOT EXISTS turn_activity_coverage (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    since TEXT NOT NULL
                ) STRICT
            """)
            _ = conn.execute(
                "INSERT INTO turn_activity_coverage (singleton, since) VALUES (1, ?) "
                "ON CONFLICT (singleton) DO NOTHING",
                (_utc(now),),
            )
            _ = conn.execute(
                "DELETE FROM turn_activity WHERE observed_at < ?", (_utc(now - _RETENTION),)
            )

    def record(self, agent: UUID, turn: OwnerTurnRecord) -> None:
        if not self._available:
            return
        try:
            with write_transaction(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
                _ = conn.execute(
                    "INSERT INTO turn_activity (agent, operation, status, observed_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (agent, operation, status) DO NOTHING",
                    (str(agent), turn.inbox_operation_id, turn.status.value, _utc(self.clock())),
                )
        except (OSError, SQLiteError, WriteConnectionRejectedError):
            self._available = False
            logger.warning("Unable to record observed Owner turn activity")

    def snapshot(self, hours: OwnerUsageWindow, running: int) -> LiveOwnerUsage:
        if not self._available:
            raise ValueError("Owner activity index is unavailable")
        now = self.clock()
        duration = timedelta(minutes=5) if hours == 0 else timedelta(hours=hours)
        with read_transaction(self.database, timeout_s=_TIMEOUT_S) as conn:
            since = object_of(conn.execute("SELECT since FROM turn_activity_coverage").fetchone)
            row = object_of(conn.execute(_WINDOW, (_utc(now - duration), _utc(now))).fetchone)
        match since:
            case (str() as recorded_since,):
                pass
            case _:
                raise ValueError("Owner activity coverage is unavailable")
        match row:
            case (
                int() as agents,
                int() as started,
                int() as completed,
                int() as failed,
                int() as unknown,
            ):
                activity = (
                    OwnerTurnActivity(
                        agents=agents,
                        started=started,
                        completed=completed,
                        failed=failed,
                        reconciliation_required=unknown,
                    )
                    if agents
                    else None
                )
            case _:
                raise ValueError("Owner activity window is unavailable")
        return LiveOwnerUsage(
            node=self.node,
            as_of=now,
            window_hours=hours,
            activity=activity,
            running=running,
            recording_since=max(datetime.fromisoformat(recorded_since), now - _RETENTION),
        )

    async def read(self, raw: bytes, running: int) -> tuple[int, bytes, str]:
        try:
            request = OwnerUsageRequest.model_validate_json(raw)
        except ValueError:
            return 400, b'{"error":"invalid Owner usage window"}', "application/json"
        try:
            snapshot = await asyncio.to_thread(self.snapshot, request.hours, running)
        except (OSError, SQLiteError, ValueError, WriteConnectionRejectedError):
            return 503, b'{"error":"Owner usage is unavailable"}', "application/json"
        return 200, snapshot.model_dump_json().encode(), "application/json"
