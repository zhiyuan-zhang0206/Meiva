from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.host.boundary.untyped import object_of

from .occurrence import OccurrenceKey, OccurrenceState
from .owner_definition import (
    OwnerScheduleDefinition,
    install_owner_schedule_schema,
    read_owner_schedules,
)
from .owner_read_store import (
    ScheduleError,
    ScheduleOutcome,
    ScheduleReadUnavailableError,
    install_read_store,
    read_runtime_evidence,
    read_scope,
)
from .sqlite_store import install_occurrence_schema, read_occurrence

_Identifier = Annotated[int, Field(gt=0, le=2**63 - 1)]
type ScheduleStatus = Literal["scheduled", "running", "stopped", "error", "completed", "cancelled"]


class ScheduleReadSeed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    id: _Identifier
    name: str = Field(min_length=1)
    description: str | None
    enabled: bool
    status: ScheduleStatus
    last_error: ScheduleError | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    created_by_agent_id: _Identifier | None
    next_launch_at: AwareDatetime | None


class ScheduleReadRow(ScheduleReadSeed):
    machine: str
    owner_agent_id: _Identifier | None
    trigger_kind: Literal["at", "cron", "every"]
    run_at: AwareDatetime | None
    cron_expr: str | None
    interval_seconds: int | None
    timezone: str
    timeout_seconds: int


class _Stored(ScheduleReadSeed):
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class OwnerScheduleRead:
    revision: int
    rows: tuple[ScheduleReadRow, ...]
    paused: bool


def _digest(definition: OwnerScheduleDefinition) -> str:
    return sha256(definition.model_dump_json(exclude_unset=True).encode()).hexdigest()


def seed_owner_schedule_reads(
    conn: Connection,
    *,
    machine: str,
    owner_agent_id: int | None,
    generation: int,
    rows: tuple[ScheduleReadSeed, ...],
) -> None:
    if not conn.in_transaction or not machine or generation < 0:
        raise ValueError("schedule read seeding requires a verified owner staging transaction")
    if owner_agent_id is not None and owner_agent_id < 1:
        raise ValueError("schedule read scope requires a positive Agent alias")
    install_owner_schedule_schema(conn)
    definitions = {item.schedule_id: item for item in read_owner_schedules(conn)}
    seeds = {row.id: row for row in rows}
    if len(seeds) != len(rows) or seeds.keys() != definitions.keys():
        raise ScheduleReadUnavailableError("verified schedule metadata does not cover the scope")
    entries = tuple(_seed_fact(definitions[seed.id], seed) for seed in rows)
    install_occurrence_schema(conn)
    install_read_store(conn)
    prior = read_scope(conn)
    identity = (machine, owner_agent_id, generation)
    if prior is not None:
        if prior[:3] != identity:
            raise ScheduleReadUnavailableError("schedule read scope cannot be replaced")
        _verify_seed_replay(conn, entries)
        return
    _ = conn.executemany(
        "INSERT INTO owner_schedule_read_entries (schedule_id, payload) VALUES (?,?)",
        ((row.id, row.model_dump_json()) for row in entries),
    )
    _ = conn.execute(
        "INSERT INTO owner_schedule_read_scope "
        "(singleton, machine, owner_agent_id, generation, revision) VALUES (1,?,?,?,1)",
        identity,
    )


def _seed_fact(definition: OwnerScheduleDefinition, seed: ScheduleReadSeed) -> _Stored:
    if (
        seed.status == "running"
        or seed.updated_at < seed.created_at
        or (seed.enabled, seed.next_launch_at) != (definition.enabled, definition.next_launch_at)
    ):
        raise ScheduleReadUnavailableError("schedule seed differs from verified frozen state")
    return _Stored.model_validate({**seed.model_dump(), "source_digest": _digest(definition)})


def _verify_seed_replay(conn: Connection, entries: tuple[_Stored, ...]) -> None:
    if any(_read_entry(conn, row.id) != row for row in entries):
        raise ScheduleReadUnavailableError("schedule metadata differs from the current projection")


def _read_entry(conn: Connection, schedule_id: int) -> _Stored | None:
    row = object_of(
        conn.execute(
            "SELECT payload FROM owner_schedule_read_entries WHERE schedule_id=?", (schedule_id,)
        ).fetchone
    )
    if row is None:
        return None
    match row:
        case (str() as payload,):
            fact = _Stored.model_validate_json(payload)
            if fact.id == schedule_id:
                return fact
        case _:
            pass
    raise ScheduleReadUnavailableError("malformed schedule read metadata")


def _read_runtime(
    conn: Connection, definition: OwnerScheduleDefinition, row: _Stored, generation: int
) -> _Stored:
    if definition.next_launch_at is None:
        return row
    key = OccurrenceKey(str(definition.schedule_id), definition.next_launch_at)
    claim = read_occurrence(conn, key)
    if claim is None:
        return row
    evidence = read_runtime_evidence(conn, key, claim.owner_generation)
    if evidence is None or claim.owner_generation != generation:
        raise ScheduleReadUnavailableError("schedule occurrence has no current run evidence")
    if claim.state is OccurrenceState.CLAIMED:
        return row.model_copy(
            update={"status": "running", "last_error": None, "updated_at": evidence.started_at}
        )
    if claim.state is OccurrenceState.EXECUTION_UNKNOWN and evidence.finished_at is not None:
        if evidence.outcome not in {ScheduleOutcome.UNKNOWN, ScheduleOutcome.TIMEOUT}:
            raise ScheduleReadUnavailableError("schedule custody disagrees with the run outcome")
        error = (
            ScheduleError.TIMEOUT
            if evidence.outcome is ScheduleOutcome.TIMEOUT
            else ScheduleError.UNKNOWN
        )
        return row.model_copy(
            update={"status": "error", "last_error": error, "updated_at": evidence.finished_at}
        )
    raise ScheduleReadUnavailableError("schedule cursor is awaiting verified outcome advancement")


def read_local_schedule_rows(
    conn: Connection,
    *,
    machine: str,
    owner_agent_id: int | None,
    generation: int,
    paused: bool,
) -> OwnerScheduleRead:
    if not conn.in_transaction:
        raise ScheduleReadUnavailableError("schedule reads require an owner snapshot")
    scope = read_scope(conn)
    if scope is None or scope[:3] != (machine, owner_agent_id, generation):
        raise ScheduleReadUnavailableError("schedule read scope has no current coverage proof")
    count = object_of(conn.execute("SELECT count(*) FROM owner_schedule_read_entries").fetchone)
    try:
        definitions = read_owner_schedules(conn)
        if count != (len(definitions),):
            raise ScheduleReadUnavailableError("schedule metadata does not cover the current scope")
        rows = tuple(
            _project(conn, definition, machine, owner_agent_id, generation)
            for definition in definitions
        )
    except ValueError:
        raise ScheduleReadUnavailableError("invalid schedule read evidence") from None
    return OwnerScheduleRead(scope[3], rows, paused)


def _project(
    conn: Connection,
    definition: OwnerScheduleDefinition,
    machine: str,
    agent: int | None,
    generation: int,
) -> ScheduleReadRow:
    row = _read_entry(conn, definition.schedule_id)
    if row is None or row.source_digest != _digest(definition):
        raise ScheduleReadUnavailableError("schedule metadata does not match its definition")
    runtime = _read_runtime(conn, definition, row, generation)
    return ScheduleReadRow.model_validate(
        {
            **runtime.model_dump(exclude={"source_digest"}),
            "machine": machine,
            "owner_agent_id": agent,
            "trigger_kind": definition.trigger_kind,
            "run_at": definition.run_at,
            "cron_expr": definition.cron_expr,
            "interval_seconds": definition.interval_seconds,
            "timezone": definition.timezone,
            "timeout_seconds": definition.timeout_seconds,
        }
    )


def advance_schedule_read(
    conn: Connection,
    previous: OwnerScheduleDefinition,
    next_definition: OwnerScheduleDefinition,
    key: OccurrenceKey,
    generation: int,
    *,
    clear_error: bool = False,
) -> None:
    scope = read_scope(conn)
    if scope is None:
        return
    row = _read_entry(conn, previous.schedule_id)
    evidence = read_runtime_evidence(conn, key, generation)
    if (
        row is None
        or row.source_digest != _digest(previous)
        or evidence is None
        or evidence.finished_at is None
        or evidence.outcome not in {ScheduleOutcome.SUCCEEDED, ScheduleOutcome.FAILED}
        or scope[2] != generation
    ):
        raise ScheduleReadUnavailableError("schedule advancement lacks a verified run outcome")
    status: ScheduleStatus = "error"
    error = ScheduleError.FAILED
    if evidence.outcome is ScheduleOutcome.SUCCEEDED or clear_error:
        status = "scheduled" if next_definition.enabled else "completed"
        error = None
    changed = row.model_copy(
        update={
            "source_digest": _digest(next_definition),
            "enabled": next_definition.enabled,
            "next_launch_at": next_definition.next_launch_at,
            "status": status,
            "last_error": error,
            "updated_at": evidence.finished_at,
        }
    )
    _ = conn.execute(
        "UPDATE owner_schedule_read_entries SET payload=? WHERE schedule_id=?",
        (changed.model_dump_json(), row.id),
    )


def clear_schedule_configuration_error(
    conn: Connection,
    definition: OwnerScheduleDefinition,
    *,
    observed_at: datetime,
) -> bool:
    if read_scope(conn) is None:
        return False
    row = _read_entry(conn, definition.schedule_id)
    if row is None or row.source_digest != _digest(definition):
        return False
    if row.last_error is not ScheduleError.CONFIGURATION:
        return False
    if observed_at.utcoffset() is None:
        raise ValueError("schedule error time must be timezone-aware")
    status: ScheduleStatus = "scheduled" if definition.enabled else "stopped"
    changed = row.model_copy(
        update={
            "status": status,
            "last_error": None,
            "updated_at": max(row.updated_at, observed_at),
        }
    )
    _ = conn.execute(
        "UPDATE owner_schedule_read_entries SET payload=? WHERE schedule_id=?",
        (changed.model_dump_json(), row.id),
    )
    return True


def set_schedule_read_enabled(
    conn: Connection,
    previous: OwnerScheduleDefinition,
    next_definition: OwnerScheduleDefinition,
    generation: int,
    *,
    now: datetime,
) -> None:
    if now.utcoffset() is None:
        raise ValueError("schedule update requires an aware timestamp")
    scope = read_scope(conn)
    if scope is None:
        return
    row = _read_entry(conn, previous.schedule_id)
    if row is None or row.source_digest != _digest(previous) or scope[2] != generation:
        raise ScheduleReadUnavailableError("schedule update lacks verified read metadata")
    if row.status in {"completed", "cancelled"}:
        raise ValueError(f"cannot change enabled state of a {row.status} schedule")
    status: ScheduleStatus = "scheduled" if next_definition.enabled else "stopped"
    changed = row.model_copy(
        update={
            "source_digest": _digest(next_definition),
            "enabled": next_definition.enabled,
            "next_launch_at": next_definition.next_launch_at,
            "status": status,
            "last_error": None if next_definition.enabled else row.last_error,
            "updated_at": max(row.updated_at, now),
        }
    )
    _ = conn.execute(
        "UPDATE owner_schedule_read_entries SET payload=? WHERE schedule_id=?",
        (changed.model_dump_json(), row.id),
    )


def record_schedule_configuration_error(
    conn: Connection,
    definition: OwnerScheduleDefinition,
    *,
    observed_at: datetime,
) -> None:
    if read_scope(conn) is None:
        return
    row = _read_entry(conn, definition.schedule_id)
    if row is None or row.source_digest != _digest(definition):
        return
    if row.last_error is ScheduleError.CONFIGURATION:
        return
    if observed_at.utcoffset() is None:
        raise ValueError("schedule error time must be timezone-aware")
    changed = row.model_copy(
        update={
            "status": "error",
            "last_error": ScheduleError.CONFIGURATION,
            "updated_at": max(row.updated_at, observed_at),
        }
    )
    _ = conn.execute(
        "UPDATE owner_schedule_read_entries SET payload=? WHERE schedule_id=?",
        (changed.model_dump_json(), row.id),
    )
