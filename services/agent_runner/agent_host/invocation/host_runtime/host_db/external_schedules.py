from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, TypeGuard

from base.clock.recurring import RecurringTrigger, validate_timezone
from base.host.boundary.untyped import object_of, object_sequence

_VALID_TRIGGERS = frozenset({"at", "cron", "every"})
_VALID_ACTIONS = frozenset({"enable", "disable", "cancel", "run_now"})


def _format_utc(dt: datetime) -> str:
    if dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError(f"Timestamp must be timezone-aware: {raw!r}")
    return dt.astimezone(UTC)


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row(raw: object) -> tuple[object, ...]:
    if not _is_row_tuple(raw):
        raise TypeError("expected sqlite row tuple")
    return raw


def _cell_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer column, got {type(value).__name__}")
    return value


def _cell_opt_int(value: object) -> int | None:
    return None if value is None else _cell_int(value)


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string column, got {type(value).__name__}")
    return value


def _cell_opt_str(value: object) -> str | None:
    return None if value is None else _cell_str(value)


def _cell_trigger(value: object) -> Literal["at", "cron", "every"]:
    text = _cell_str(value)
    if text == "at":
        return "at"
    if text == "cron":
        return "cron"
    if text == "every":
        return "every"
    raise ValueError(f"invalid trigger_kind: {text!r}")


_COLUMNS = (
    "id, name, description, trigger_kind, target_agent_uuid, target_alias, "
    "creator_agent_uuid, creator_alias, message, run_at, cron_expr, interval_seconds, "
    "timezone, timeout_seconds, next_launch_at, enabled, status, last_error, "
    "machine, created_at, updated_at"
)


@dataclass(frozen=True, slots=True)
class ExternalScheduleRecord:
    id: int
    name: str
    description: str | None
    trigger_kind: Literal["at", "cron", "every"]
    target_agent_uuid: str
    target_alias: int | None
    creator_agent_uuid: str | None
    creator_alias: int | None
    message: str
    run_at: str | None
    cron_expr: str | None
    interval_seconds: int | None
    timezone: str
    timeout_seconds: int
    next_launch_at: str | None
    enabled: bool
    status: str
    last_error: str | None
    machine: str
    created_at: str
    updated_at: str

    def to_live_wire(self) -> dict[str, object]:
        sched_status = (
            self.status
            if self.status in {"scheduled", "running", "stopped", "error"}
            else "scheduled"
        )
        return {
            "source": "platform",
            "id": self.id,
            "external_id": None,
            "name": self.name,
            "status": sched_status,
            "trigger_kind": self.trigger_kind,
            "cron_expr": self.cron_expr,
            "interval_seconds": self.interval_seconds,
            "timezone": self.timezone,
            "run_at": self.run_at,
            "next_launch_at": self.next_launch_at,
        }

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalScheduleRecord:
        row = _row(raw_row)
        return cls(
            id=_cell_int(row[0]),
            name=_cell_str(row[1]),
            description=_cell_opt_str(row[2]),
            trigger_kind=_cell_trigger(row[3]),
            target_agent_uuid=_cell_str(row[4]),
            target_alias=_cell_opt_int(row[5]),
            creator_agent_uuid=_cell_opt_str(row[6]),
            creator_alias=_cell_opt_int(row[7]),
            message=_cell_str(row[8]),
            run_at=_cell_opt_str(row[9]),
            cron_expr=_cell_opt_str(row[10]),
            interval_seconds=_cell_opt_int(row[11]),
            timezone=_cell_str(row[12]),
            timeout_seconds=_cell_int(row[13]),
            next_launch_at=_cell_opt_str(row[14]),
            enabled=bool(_cell_int(row[15])),
            status=_cell_str(row[16]),
            last_error=_cell_opt_str(row[17]),
            machine=_cell_str(row[18]),
            created_at=_cell_str(row[19]),
            updated_at=_cell_str(row[20]),
        )

    def to_wire(self, *, read_only: bool = False) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "trigger_kind": self.trigger_kind,
            "target_agent_uuid": self.target_agent_uuid,
            "target_alias": self.target_alias,
            "creator_agent_uuid": self.creator_agent_uuid,
            "creator_alias": self.creator_alias,
            "message": self.message,
            "run_at": self.run_at,
            "cron_expr": self.cron_expr,
            "interval_seconds": self.interval_seconds,
            "timezone": self.timezone,
            "timeout_seconds": self.timeout_seconds,
            "next_launch_at": self.next_launch_at,
            "enabled": self.enabled,
            "status": self.status,
            "last_error": self.last_error,
            "machine": self.machine,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "source": "external",
            "read_only": read_only,
        }


def _compute_next_launch(
    *,
    trigger_kind: Literal["at", "cron", "every"],
    run_at: str | None,
    cron_expr: str | None,
    interval_seconds: int | None,
    timezone: str,
    timeout_seconds: int,
    now: datetime,
) -> tuple[str | None, str | None, int | None, str]:
    validate_timezone(timezone)
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be >= 1")
    if trigger_kind == "at":
        if not run_at:
            raise ValueError("trigger_kind='at' requires run_at")
        if cron_expr is not None or interval_seconds is not None:
            raise ValueError("trigger_kind='at' cannot specify cron_expr or interval_seconds")
        parsed = _parse_utc(run_at)
        normalized = _format_utc(parsed)
        return normalized, None, None, normalized
    trigger = RecurringTrigger(
        kind=trigger_kind,
        cron_expr=cron_expr,
        interval_seconds=interval_seconds,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
    )
    next_dt = trigger.next_launch(now=now, cluster_timezone=timezone)
    if run_at is not None:
        raise ValueError("recurring schedules cannot specify run_at")
    return None, cron_expr, interval_seconds, _format_utc(next_dt)


class ExternalScheduleStore:
    def create_schedule(
        self,
        conn: sqlite3.Connection,
        *,
        name: str,
        description: str | None,
        trigger_kind: str,
        target_agent_uuid: str,
        target_alias: int | None,
        creator_agent_uuid: str | None = None,
        creator_alias: int | None = None,
        message: str | None,
        script: str | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        interval_seconds: int | None = None,
        timezone: str | None = None,
        timeout_seconds: int = 600,
        enabled: bool = True,
        machine: str,
        now: datetime,
    ) -> ExternalScheduleRecord:
        if script is not None:
            raise ValueError(
                "Unsigned script schedules are not supported in PG-free mode; provide message instead"
            )
        if message is None or not message.strip():
            raise ValueError("Schedule message must be a non-empty string")
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Schedule name must be non-empty")
        if trigger_kind not in _VALID_TRIGGERS:
            raise ValueError(f"trigger_kind must be one of {sorted(_VALID_TRIGGERS)}")
        kind = _cell_trigger(trigger_kind)
        tz = (timezone or "UTC").strip() or "UTC"
        norm_run_at, norm_cron, norm_interval, computed_next = _compute_next_launch(
            trigger_kind=kind,
            run_at=run_at,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            timezone=tz,
            timeout_seconds=timeout_seconds,
            now=now,
        )
        now_iso = _format_utc(now)
        next_launch_at = computed_next if enabled else None
        status = "scheduled" if enabled else "stopped"
        cursor = conn.execute(
            """
            INSERT INTO external_schedules (
                name, description, trigger_kind, target_agent_uuid, target_alias,
                creator_agent_uuid, creator_alias, message, run_at, cron_expr, interval_seconds,
                timezone, timeout_seconds, next_launch_at, enabled, status, last_error,
                machine, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                cleaned_name,
                description,
                kind,
                target_agent_uuid,
                target_alias,
                creator_agent_uuid,
                creator_alias,
                message,
                norm_run_at,
                norm_cron,
                norm_interval,
                tz,
                timeout_seconds,
                next_launch_at,
                int(enabled),
                status,
                machine,
                now_iso,
                now_iso,
            ),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("Failed to insert external_schedules row")
        created = self.get_schedule(conn, int(cursor.lastrowid))
        if created is None:
            raise RuntimeError("External schedule disappeared after insert")
        return created

    def get_schedule(
        self, conn: sqlite3.Connection, schedule_id: int
    ) -> ExternalScheduleRecord | None:
        raw = object_of(
            conn.execute(
                """
                SELECT id, name, description, trigger_kind, target_agent_uuid, target_alias,
                       creator_agent_uuid, creator_alias, message, run_at, cron_expr, interval_seconds,
                       timezone, timeout_seconds, next_launch_at, enabled, status, last_error,
                       machine, created_at, updated_at
                FROM external_schedules WHERE id = ?
                """,
                (schedule_id,),
            ).fetchone
        )
        return None if raw is None else ExternalScheduleRecord.from_row(raw)

    def list_schedules(self, conn: sqlite3.Connection) -> tuple[ExternalScheduleRecord, ...]:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, name, description, trigger_kind, target_agent_uuid, target_alias,
                       creator_agent_uuid, creator_alias, message, run_at, cron_expr, interval_seconds,
                       timezone, timeout_seconds, next_launch_at, enabled, status, last_error,
                       machine, created_at, updated_at
                FROM external_schedules ORDER BY id ASC
                """
            ).fetchall()
        )
        return tuple(ExternalScheduleRecord.from_row(row) for row in rows)

    def manage_schedule(
        self, conn: sqlite3.Connection, schedule_id: int, action: str, *, now: datetime
    ) -> ExternalScheduleRecord:
        if action not in _VALID_ACTIONS:
            raise ValueError(f"manage_schedule action must be one of {sorted(_VALID_ACTIONS)}")
        rec = self.get_schedule(conn, schedule_id)
        if rec is None:
            raise LookupError(f"Unknown schedule_id: {schedule_id}")
        now_iso = _format_utc(now)
        if action == "cancel":
            _ = conn.execute(
                """
                UPDATE external_schedules
                SET enabled = 0, status = 'cancelled', next_launch_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, schedule_id),
            )
        elif action == "disable":
            if rec.status == "cancelled":
                raise ValueError("Cannot disable a cancelled schedule")
            _ = conn.execute(
                """
                UPDATE external_schedules
                SET enabled = 0, status = 'stopped', next_launch_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, schedule_id),
            )
        elif action == "enable":
            if rec.status == "cancelled":
                raise ValueError("Cannot enable a cancelled schedule")
            _, _, _, next_launch = _compute_next_launch(
                trigger_kind=rec.trigger_kind,
                run_at=rec.run_at,
                cron_expr=rec.cron_expr,
                interval_seconds=rec.interval_seconds,
                timezone=rec.timezone,
                timeout_seconds=rec.timeout_seconds,
                now=now,
            )
            _ = conn.execute(
                """
                UPDATE external_schedules
                SET enabled = 1, status = 'scheduled', next_launch_at = ?, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (next_launch, now_iso, schedule_id),
            )
        else:
            if rec.status == "cancelled":
                raise ValueError("Cannot run a cancelled schedule")
            _ = conn.execute(
                "UPDATE external_schedules SET updated_at = ? WHERE id = ?",
                (now_iso, schedule_id),
            )
        updated = self.get_schedule(conn, schedule_id)
        if updated is None:
            raise RuntimeError("External schedule disappeared after update")
        return updated

    def claim_due_schedules(
        self, conn: sqlite3.Connection, *, now: datetime, limit: int = 20
    ) -> list[tuple[ExternalScheduleRecord, str]]:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, name, description, trigger_kind, target_agent_uuid, target_alias,
                       creator_agent_uuid, creator_alias, message, run_at, cron_expr, interval_seconds,
                       timezone, timeout_seconds, next_launch_at, enabled, status, last_error,
                       machine, created_at, updated_at
                FROM external_schedules
                WHERE enabled = 1 AND status = 'scheduled' AND next_launch_at IS NOT NULL
                ORDER BY next_launch_at ASC, id ASC
                """,
            ).fetchall()
        )
        now_utc = now.astimezone(UTC)
        now_iso = _format_utc(now_utc)
        claimed: list[tuple[ExternalScheduleRecord, str]] = []
        for raw_row in rows:
            if len(claimed) >= limit:
                break
            rec = ExternalScheduleRecord.from_row(raw_row)
            if rec.next_launch_at is None:
                continue
            due_dt = _parse_utc(rec.next_launch_at)
            if due_dt > now_utc:
                continue
            fired_slot = rec.next_launch_at
            if rec.trigger_kind == "at":
                _ = conn.execute(
                    """
                    UPDATE external_schedules
                    SET enabled = 0, status = 'completed', next_launch_at = NULL,
                        last_error = NULL, updated_at = ?
                    WHERE id = ? AND enabled = 1 AND next_launch_at = ?
                    """,
                    (now_iso, rec.id, fired_slot),
                )
            else:
                _, _, _, next_launch = _compute_next_launch(
                    trigger_kind=rec.trigger_kind,
                    run_at=rec.run_at,
                    cron_expr=rec.cron_expr,
                    interval_seconds=rec.interval_seconds,
                    timezone=rec.timezone,
                    timeout_seconds=rec.timeout_seconds,
                    now=max(now_utc, due_dt),
                )
                _ = conn.execute(
                    """
                    UPDATE external_schedules
                    SET next_launch_at = ?, last_error = NULL, updated_at = ?
                    WHERE id = ? AND enabled = 1 AND next_launch_at = ?
                    """,
                    (next_launch, now_iso, rec.id, fired_slot),
                )
            claimed.append((rec, fired_slot))
        return claimed

    def record_dispatch_result(
        self,
        conn: sqlite3.Connection,
        schedule_id: int,
        *,
        last_error: str | None,
        now: datetime,
    ) -> ExternalScheduleRecord:
        now_iso = _format_utc(now)
        if last_error is None:
            _ = conn.execute(
                "UPDATE external_schedules SET last_error = NULL, updated_at = ? WHERE id = ?",
                (now_iso, schedule_id),
            )
        else:
            _ = conn.execute(
                "UPDATE external_schedules SET last_error = ?, status = 'error', updated_at = ? WHERE id = ?",
                (last_error[:500], now_iso, schedule_id),
            )
        updated = self.get_schedule(conn, schedule_id)
        if updated is None:
            raise LookupError(f"Unknown schedule_id: {schedule_id}")
        return updated
