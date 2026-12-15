from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from base import telemetry
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from base.log import logger

_DEFAULT_TIMEOUT_S = 5.0

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS computer_audit_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        event_type TEXT NOT NULL,
        agent_id INTEGER NOT NULL,
        source TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_computer_audit_events_type_ts
        ON computer_audit_events (event_type, ts)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_computer_audit_events_agent_ts
        ON computer_audit_events (agent_id, ts)
    """,
)


def audit_db_path(home: Path) -> Path:
    return home / "state" / "computer-audit.sqlite3"


def _ensure_private_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    path.chmod(0o600)


def _chmod_sidecars(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{path}{suffix}")
        if candidate.exists():
            with suppress(OSError):
                candidate.chmod(0o600)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _decode_row(raw: object) -> dict[str, object] | None:
    match raw:
        case (
            int() as row_id,
            str() as ts,
            str() as ev_type,
            int() as aid,
            str() as src,
            str() as payload_raw,
        ):
            return {
                "id": row_id,
                "ts": ts,
                "event_type": ev_type,
                "agent_id": aid,
                "source": src,
                "payload": object_of(json.loads, payload_raw),
            }
        case _:
            return None


class SqliteAuditStore:
    def __init__(
        self,
        path: Path,
        *,
        darwin: bool = False,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
    ) -> None:
        self.path = path
        self._darwin = darwin
        self._timeout_s = timeout_s
        self._lock = threading.Lock()
        _ensure_private_file(path)
        with write_transaction(path, darwin=darwin, timeout_s=timeout_s) as conn:
            for stmt in _SCHEMA_STATEMENTS:
                _ = conn.execute(stmt)
        _chmod_sidecars(path)

    def record(
        self,
        event_type: str,
        agent_id: int,
        payload: Mapping[str, object],
        *,
        source: str | None = None,
        now: datetime | None = None,
    ) -> int:
        event_source = source if source is not None else f"agent:{agent_id}"
        payload_dict = dict(payload)
        ts_dt = datetime(1970, 1, 1, tzinfo=UTC) if now is None else now.astimezone(UTC)
        ts = _iso_utc(ts_dt)
        payload_json = json.dumps(payload_dict, ensure_ascii=False, default=str)
        with (
            self._lock,
            write_transaction(self.path, darwin=self._darwin, timeout_s=self._timeout_s) as conn,
        ):
            cur = conn.execute(
                "INSERT INTO computer_audit_events (ts, event_type, agent_id, source, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (ts, event_type, agent_id, event_source, payload_json),
            )
            row_id = int(cur.lastrowid or 0)
        _chmod_sidecars(self.path)
        self._emit_telemetry(event_type, agent_id, event_source, payload_dict, ts=ts_dt)
        return row_id

    @staticmethod
    def _emit_telemetry(
        event_type: str,
        agent_id: int,
        source: str,
        payload: dict[str, object],
        *,
        ts: datetime,
    ) -> None:
        try:
            trace_id, span_id = telemetry.capture_trace_ids()
            event = telemetry.Event(
                ts=ts,
                trace_id=trace_id,
                span_id=span_id,
                agent_id=agent_id,
                machine="",
                cluster="",
                process=telemetry.process_name(),
                category="audit",
                event_name=event_type,
                level="info",
                source=source,
                target_agent_id=None,
                attributes=payload,
            )
            telemetry.emit_prepared(event)
        except Exception as exc:
            logger.warning("[computer-mcp] non-blocking telemetry emit failed: {}", exc)

    def list_events(
        self,
        *,
        event_type: str | None = None,
        agent_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        with (
            self._lock,
            read_transaction(self.path, timeout_s=self._timeout_s) as conn,
        ):
            cur = conn.execute(
                "SELECT id, ts, event_type, agent_id, source, payload_json "
                "FROM computer_audit_events "
                "WHERE (? IS NULL OR event_type = ?) AND (? IS NULL OR agent_id = ?) "
                "ORDER BY id ASC LIMIT ?",
                (event_type, event_type, agent_id, agent_id, limit),
            )
            raw_rows = object_of(cur.fetchall)
        if not is_object_list(raw_rows):
            return []
        events: list[dict[str, object]] = []
        for raw in raw_rows:
            decoded = _decode_row(raw)
            if decoded is not None:
                events.append(decoded)
        return events

    def close(self) -> None:
        return None
