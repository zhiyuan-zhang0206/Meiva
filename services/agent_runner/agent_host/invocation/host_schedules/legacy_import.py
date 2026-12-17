from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from base.db.sqlite.write import backup_to, read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence

from .plan import ScheduleTrigger
from .store import (
    NewSchedule,
    insert_schedule,
    install_node_schedule_schema,
    install_schedule_schema,
    parse_instant,
    row_values,
)

# meiva:note
# The one-shot import of the legacy schedule stores
# (docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md, "Migration"). The host
# runs it at start while `host.db` still has a legacy table, before anything else writes. Each
# database is copied beside itself (`<db>.pre-schedule-import`) and imported in one transaction
# that also drops its legacy tables; `host.db` goes last, so its legacy tables are the marker
# that an import is still due. Rolling back is manual: stop the host and restore the copies.
# An `agent.db` that cannot be imported is left as it was: its agent and the reason are recorded
# in `host.db` (`schedule_import_failures`), `meiva schedules ls` shows them, and every later
# start tries that database again, so the fix is to repair it and restart the host.
# This module is deleted once every host has imported.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

_log = logging.getLogger(__name__)

_OBJECT: Final = TypeAdapter(dict[str, object])
BACKUP_SUFFIX: Final[str] = ".pre-schedule-import"

_AGENT_LEGACY: Final[tuple[str, ...]] = (
    "host_schedule_read_runtime",
    "host_schedule_read_entries",
    "host_schedule_read_scope",
    "schedule_wake_intents",
    "schedule_occurrences",
    "host_schedule_definitions",
)
_NODE_LEGACY: Final[tuple[str, ...]] = (
    *_AGENT_LEGACY,
    "machine_schedule_scope",
    "machine_schedule_remote_effects",
    "external_schedules",
    "cluster_schedule_runs",
    "cluster_schedules",
)

# Rows the operator retired rather than imported (decision D7): the Codex usage collector.
_RETIRED_NAMES: Final[frozenset[str]] = frozenset({"meiva_usage:codex-user"})


_FAILURES: Final = "schedule_import_failures"
_FAILURES_SCHEMA: Final = (
    "CREATE TABLE IF NOT EXISTS schedule_import_failures (agent_uuid TEXT PRIMARY KEY, "
    "error TEXT NOT NULL CHECK (error <> ''), failed_at TEXT NOT NULL)"
)
_REASON_LIMIT: Final = 500


class LegacyImportError(ValueError): ...


# meiva:note
# What a host start still has to import: everything, while `host.db` holds a legacy table, or
# only the `agent.db` files an earlier start could not import.
@dataclass(frozen=True, slots=True)
class PendingImport:
    first: bool
    failed: frozenset[UUID]


@dataclass(frozen=True, slots=True)
class _Legacy:
    schedule_id: int
    name: str
    description: str | None
    created_at: datetime
    trigger: ScheduleTrigger
    timeout_seconds: int
    next_fire_at: datetime | None
    last_error: str | None
    script: str | None
    target: str | None
    message: str | None
    created_by: str | None


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
    return {str(row_values(row)[0]) for row in object_sequence(rows)}


def _failures(conn: sqlite3.Connection) -> tuple[tuple[UUID, str], ...]:
    if _FAILURES not in _tables(conn):
        return ()
    rows = conn.execute(
        "SELECT agent_uuid, error FROM schedule_import_failures ORDER BY agent_uuid"
    )
    found: list[tuple[UUID, str]] = []
    for row in object_sequence(rows.fetchall()):
        agent, error = row_values(row)
        found.append((UUID(_text(agent)), _text(error)))
    return tuple(found)


def pending_import(host_db: Path) -> PendingImport | None:
    with read_transaction(host_db, timeout_s=30.0) as conn:
        first = bool(_tables(conn) & set(_NODE_LEGACY))
        failed = frozenset(agent for agent, _ in _failures(conn))
    return PendingImport(first, failed) if first or failed else None


def read_import_failures(host_db: Path) -> tuple[tuple[UUID, str], ...]:
    """Each agent whose legacy schedules a host start could not import, with the reason."""
    with read_transaction(host_db, timeout_s=30.0) as conn:
        return _failures(conn)


def _record_failures(
    conn: sqlite3.Connection,
    attempted: Iterable[UUID],
    failures: Mapping[UUID, str],
    now: datetime,
) -> None:
    _ = conn.execute(_FAILURES_SCHEMA)
    for agent in attempted:
        if agent not in failures:
            _ = conn.execute(
                "DELETE FROM schedule_import_failures WHERE agent_uuid = ?", (str(agent),)
            )
    for agent, error in failures.items():
        _ = conn.execute(
            "INSERT INTO schedule_import_failures (agent_uuid, error, failed_at) VALUES (?, ?, ?) "
            "ON CONFLICT(agent_uuid) DO UPDATE SET error = excluded.error, "
            "failed_at = excluded.failed_at",
            (str(agent), error, now.isoformat()),
        )


def _reason(exc: Exception) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text[:_REASON_LIMIT]


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise LegacyImportError("legacy schedule column is not text")
    return value


def _number(value: object) -> int:
    if not isinstance(value, int):
        raise LegacyImportError("legacy schedule column is not an integer")
    return value


def _object(raw: object) -> Mapping[str, object]:
    if not isinstance(raw, dict):
        raise LegacyImportError("legacy schedule payload is not an object")
    return _OBJECT.validate_python(raw)


def _opt_str(payload: Mapping[str, object], name: str) -> str | None:
    value = payload.get(name)
    if value is not None and not isinstance(value, str):
        raise LegacyImportError(f"legacy field {name} is not text")
    return value


def _opt_int(payload: Mapping[str, object], name: str) -> int | None:
    value = payload.get(name)
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        raise LegacyImportError(f"legacy field {name} is not an integer")
    return value


def _req_int(payload: Mapping[str, object], name: str) -> int:
    value = _opt_int(payload, name)
    if value is None:
        raise LegacyImportError(f"legacy field {name} is missing")
    return value


def _req_str(payload: Mapping[str, object], name: str) -> str:
    value = _opt_str(payload, name)
    if value is None:
        raise LegacyImportError(f"legacy field {name} is missing")
    return value


def _instant(value: str | None) -> datetime | None:
    return None if value is None else parse_instant(value)


def _trigger(payload: Mapping[str, object], kind_field: str) -> ScheduleTrigger:
    return ScheduleTrigger.model_validate(
        {
            "kind": _req_str(payload, kind_field),
            "timezone": _req_str(payload, "timezone"),
            "run_at": _instant(_opt_str(payload, "run_at")),
            "cron_expr": _opt_str(payload, "cron_expr"),
            "interval_seconds": _opt_int(payload, "interval_seconds"),
        }
    )


def _read_entries(conn: sqlite3.Connection) -> dict[int, Mapping[str, object]]:
    if "host_schedule_read_entries" not in _tables(conn):
        return {}
    rows = conn.execute("SELECT schedule_id, payload FROM host_schedule_read_entries").fetchall()
    entries: dict[int, Mapping[str, object]] = {}
    for row in object_sequence(rows):
        schedule_id, payload = row_values(row)
        decoded = object_of(json.loads, _text(payload))
        entries[_number(schedule_id)] = _object(decoded)
    return entries


def _definitions(conn: sqlite3.Connection, created_by: str, now: datetime) -> list[_Legacy]:
    if "host_schedule_definitions" not in _tables(conn):
        return []
    meta = _read_entries(conn)
    rows = conn.execute(
        "SELECT schedule_id, definition_json FROM host_schedule_definitions ORDER BY schedule_id"
    ).fetchall()
    found: list[_Legacy] = []
    for row in object_sequence(rows):
        schedule_id, raw = row_values(row)
        decoded = object_of(json.loads, _text(raw))
        definition = _object(decoded)
        if definition.get("secret_env_vars"):
            raise LegacyImportError(f"schedule {schedule_id} uses secret environment variables")
        wake = definition.get("wake")
        info = meta.get(_number(schedule_id), {})
        error = info.get("last_error")
        found.append(
            _Legacy(
                schedule_id=_number(schedule_id),
                name=_opt_str(info, "name") or f"schedule-{schedule_id}",
                description=_opt_str(info, "description"),
                created_at=_instant(_opt_str(info, "created_at")) or now,
                trigger=_trigger(definition, "trigger_kind"),
                timeout_seconds=_req_int(definition, "timeout_seconds"),
                next_fire_at=_instant(_opt_str(definition, "next_launch_at"))
                if definition.get("enabled") is True
                else None,
                last_error=None if error is None else json.dumps(error),
                script=None if wake is not None else _req_str(definition, "script"),
                target=None if wake is None else _req_str(_object(wake), "agent"),
                message=None if wake is None else _req_str(_object(wake), "content"),
                created_by=created_by,
            )
        )
    return found


def _external(conn: sqlite3.Connection, now: datetime) -> list[_Legacy]:
    if "external_schedules" not in _tables(conn):
        return []
    cursor = conn.execute("SELECT * FROM external_schedules ORDER BY id")
    names = [str(column[0]) for column in cursor.description]
    records: list[Mapping[str, object]] = [
        dict(zip(names, row_values(row), strict=True)) for row in object_sequence(cursor.fetchall())
    ]
    found: list[_Legacy] = []
    for record in records:
        creator = _opt_str(record, "creator_agent_uuid")
        enabled = _opt_int(record, "enabled") == 1
        found.append(
            _Legacy(
                schedule_id=_req_int(record, "id"),
                name=_req_str(record, "name"),
                description=_opt_str(record, "description"),
                created_at=_instant(_opt_str(record, "created_at")) or now,
                trigger=_trigger(record, "trigger_kind"),
                timeout_seconds=_req_int(record, "timeout_seconds"),
                next_fire_at=_instant(_opt_str(record, "next_launch_at")) if enabled else None,
                last_error=_opt_str(record, "last_error"),
                script=None,
                target=_req_str(record, "target_agent_uuid"),
                message=_req_str(record, "message"),
                created_by=None if creator is None else f"agent:{creator}",
            )
        )
    return found


def _insert(
    conn: sqlite3.Connection,
    legacy: _Legacy,
    *,
    schedule_id: int | None,
    now: datetime,
) -> None:
    if legacy.script is None:
        new = NewSchedule(
            name=legacy.name,
            description=legacy.description,
            trigger=legacy.trigger,
            action="message",
            timeout_seconds=legacy.timeout_seconds,
            next_fire_at=legacy.next_fire_at,
            created_by=legacy.created_by,
            target_agent_uuid=str(UUID(legacy.target or "")),
            message=legacy.message,
            last_error=legacy.last_error,
        )
    else:
        new = NewSchedule(
            name=legacy.name,
            description=legacy.description,
            trigger=legacy.trigger,
            action="script",
            timeout_seconds=legacy.timeout_seconds,
            next_fire_at=legacy.next_fire_at,
            created_by=legacy.created_by,
            script_text=legacy.script,
            last_error=legacy.last_error,
        )
    _ = insert_schedule(conn, new, now=now, schedule_id=schedule_id, created_at=legacy.created_at)


def _drop(conn: sqlite3.Connection, tables: Iterable[str]) -> None:
    present = _tables(conn)
    for table in tables:
        if table in present:
            _ = conn.execute(f'DROP TABLE "{table}"')


# The copy is taken just before the import's own transaction; nothing else writes in between,
# because the import runs at host start before any writer.
def _backup(database: Path, *, darwin: bool) -> None:
    with read_transaction(database, timeout_s=30.0) as snapshot:
        backup_to(
            snapshot,
            database.with_name(database.name + BACKUP_SUFFIX),
            darwin=darwin,
            timeout_s=30.0,
        )


# meiva:note
# Whether an `agent.db` holds legacy definitions, read without a write lock: a host has thousands
# of agent databases and almost none have schedules. One without definitions is not touched; its
# empty legacy tables have no reader once this release runs.
def _has_definitions(database: Path) -> bool:
    with read_transaction(database, timeout_s=30.0) as conn:
        if "host_schedule_definitions" not in _tables(conn):
            return False
        return (
            object_of(conn.execute("SELECT 1 FROM host_schedule_definitions").fetchone) is not None
        )


def _import_agent(database: Path, agent: UUID, *, darwin: bool, now: datetime) -> int:
    if not _has_definitions(database):
        return 0
    _backup(database, darwin=darwin)
    with write_transaction(database, darwin=darwin, timeout_s=30.0) as conn:
        if not (_tables(conn) & set(_AGENT_LEGACY)):
            return 0
        rows = _definitions(conn, f"agent:{agent}", now)
        if any(row.script is not None for row in rows):
            raise LegacyImportError("an agent schedule only delivers a message")
        install_schedule_schema(conn)
        for row in rows:
            _insert(conn, row, schedule_id=row.schedule_id, now=now)
        _drop(conn, _AGENT_LEGACY)
        return len(rows)


# meiva:note
# Legacy external (store C) rows take fresh ids in `host.db`; definition rows keep theirs, so
# `meiva schedules` keys stay the same. The legacy script approvals are not carried over: the
# approval plane is deleted (decision record, "Approvals").
def _import_node(
    database: Path,
    node: str,
    agents: tuple[frozenset[UUID], Mapping[UUID, str]],
    *,
    legacy_workspace: Path | None,
    work_root: Path,
    darwin: bool,
    now: datetime,
) -> int:
    _backup(database, darwin=darwin)
    with write_transaction(database, darwin=darwin, timeout_s=30.0) as conn:
        definitions = _definitions(conn, f"machine-schedule:{node}", now)
        external = _external(conn, now)
        install_node_schedule_schema(conn)
        imported = 0
        for row in definitions:
            if row.name in _RETIRED_NAMES:
                _log.info("Schedule %s (%s) is retired, not imported", row.schedule_id, row.name)
                continue
            _insert(conn, row, schedule_id=row.schedule_id, now=now)
            if (
                row.script is not None
                and legacy_workspace is not None
                and legacy_workspace.is_dir()
            ):
                _ = shutil.copytree(
                    legacy_workspace, work_root / str(row.schedule_id), dirs_exist_ok=True
                )
            imported += 1
        for row in external:
            _insert(conn, row, schedule_id=None, now=now)
            imported += 1
        _drop(conn, _NODE_LEGACY)
        _record_failures(conn, agents[0], agents[1], now)
        return imported


def _import_agents(
    agents: Iterable[tuple[UUID, Path]], *, darwin: bool, now: datetime
) -> tuple[frozenset[UUID], dict[UUID, str]]:
    attempted: set[UUID] = set()
    failures: dict[UUID, str] = {}
    for agent, database in agents:
        attempted.add(agent)
        if not database.is_file():
            continue
        try:
            count = _import_agent(database, agent, darwin=darwin, now=now)
        except (LegacyImportError, ValueError, sqlite3.Error) as exc:
            failures[agent] = _reason(exc)
            _log.error("Schedules of agent %s were not imported; left as they were: %s", agent, exc)
            continue
        if count:
            _log.info("Imported %d schedules of agent %s", count, agent)
    return frozenset(attempted), failures


def import_legacy_schedules(
    host_db: Path,
    node: str,
    agents: Iterable[tuple[UUID, Path]],
    *,
    legacy_workspace: Path | None,
    work_root: Path,
    darwin: bool,
    now: datetime,
) -> None:
    outcome = _import_agents(agents, darwin=darwin, now=now)
    pending = pending_import(host_db)
    if pending is None or not pending.first:
        with write_transaction(host_db, darwin=darwin, timeout_s=30.0) as conn:
            _record_failures(conn, outcome[0], outcome[1], now)
        return
    count = _import_node(
        host_db,
        node,
        outcome,
        legacy_workspace=legacy_workspace,
        work_root=work_root,
        darwin=darwin,
        now=now,
    )
    _log.info("Imported %d node schedules; legacy schedule tables dropped", count)
