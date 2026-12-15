from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from base.agents.incarnation.identity import parse_agent_uuid
from base.clock.recurring import CronExprError, RecurringTrigger, validate_timezone
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_schedule_definitions (
    schedule_id INTEGER PRIMARY KEY CHECK (schedule_id > 0),
    definition_json TEXT NOT NULL CHECK (json_valid(definition_json) = 1)
) STRICT
"""
_DefinitionID = Annotated[int, Field(gt=0, le=2**63 - 1)]
_EnvironmentName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class ScheduleWake(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    agent: UUID
    content: str

    @field_validator("agent")
    @classmethod
    def _uuid_v7(cls, value: UUID) -> UUID:
        return parse_agent_uuid(value)


class HostScheduleDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    schedule_id: _DefinitionID
    trigger_kind: Literal["at", "cron", "every"]
    script: str = Field(min_length=1, pattern=r"\S")
    timeout_seconds: int = Field(gt=0, le=2**31 - 1)
    next_launch_at: AwareDatetime | None
    enabled: bool
    run_at: AwareDatetime | None
    cron_expr: str | None
    interval_seconds: int | None
    timezone: str
    secret_env_vars: tuple[_EnvironmentName, ...]
    wake: ScheduleWake | None = None

    @field_validator("next_launch_at", "run_at")
    @classmethod
    def _normalize_time(cls, value: datetime | None) -> datetime | None:
        return None if value is None else value.astimezone(UTC)

    @model_validator(mode="after")
    def _validate_definition(self) -> Self:
        if self.enabled != (self.next_launch_at is not None):
            raise ValueError("enabled host schedule must have a launch cursor")
        if self.trigger_kind == "at":
            validate_timezone(self.timezone)
            if (
                self.run_at is None
                or self.cron_expr is not None
                or self.interval_seconds is not None
            ):
                raise ValueError("an at schedule requires run_at and has no recurrence")
        else:
            if self.run_at is not None:
                raise ValueError("a recurring schedule cannot have run_at")
            try:
                self.recurring().validate()
            except CronExprError as exc:
                raise ValueError(str(exc)) from exc
        if len(set(self.secret_env_vars)) != len(self.secret_env_vars):
            raise ValueError("schedule secret environment names must be distinct")
        return self

    @property
    def script_digest(self) -> str:
        return sha256(self.script.encode("utf-8")).hexdigest()

    @property
    def approval_digest(self) -> str:
        wake = self.wake
        if wake is None:
            return self.script_digest
        return body_digest(
            canonical_json(
                {
                    "domain": "meiva.schedule-wake.v1",
                    "script": self.script_digest,
                    "target": str(wake.agent),
                    "content": wake.content,
                }
            )
        )

    def recurring(self) -> RecurringTrigger:
        if self.trigger_kind == "at":
            raise ValueError("the schedule has no recurrence")
        return RecurringTrigger(
            self.trigger_kind,
            self.cron_expr,
            self.interval_seconds,
            self.timezone,
            self.timeout_seconds,
        )


def install_host_schedule_schema(conn: Connection) -> None:
    _ = migrate_agent_db(conn)
    _ = conn.execute(_SCHEMA)


def read_host_schedule(conn: Connection, schedule_id: int) -> HostScheduleDefinition | None:
    if not _has_schema(conn):
        return None
    result = conn.execute(
        "SELECT schedule_id, definition_json FROM host_schedule_definitions WHERE schedule_id = ?",
        (schedule_id,),
    )
    row = object_of(result.fetchone)
    return None if row is None else _decode(row)


def read_host_schedules(conn: Connection) -> tuple[HostScheduleDefinition, ...]:
    if not _has_schema(conn):
        return ()
    rows = conn.execute(
        "SELECT schedule_id, definition_json FROM host_schedule_definitions ORDER BY schedule_id"
    )
    return tuple(_decode(row) for row in object_sequence(rows.fetchall()))


def import_host_schedule(conn: Connection, definition: HostScheduleDefinition) -> None:
    if not conn.in_transaction:
        raise RuntimeError("schedule import must share the host staging transaction")
    current = read_host_schedule(conn, definition.schedule_id)
    if current is not None:
        if current != definition:
            raise ValueError("schedule definition conflicts with a committed definition")
        return
    _ = conn.execute(
        "INSERT INTO host_schedule_definitions (schedule_id, definition_json) VALUES (?, ?)",
        (definition.schedule_id, definition.model_dump_json(exclude_unset=True)),
    )


def advance_host_schedule(
    conn: Connection, definition: HostScheduleDefinition, *, finished_at: datetime
) -> HostScheduleDefinition:
    if not conn.in_transaction:
        raise RuntimeError("schedule advancement must share the host transaction")
    if definition.next_launch_at is None or finished_at.utcoffset() is None:
        raise ValueError("schedule advancement requires a cursor and an aware finish time")
    next_launch = (
        None
        if definition.trigger_kind == "at"
        else definition.recurring().next_launch(
            now=max(definition.next_launch_at, finished_at), cluster_timezone=definition.timezone
        )
    )
    updated = definition.model_copy(
        update={"next_launch_at": next_launch, "enabled": next_launch is not None}
    )
    cursor = conn.execute(
        "UPDATE host_schedule_definitions SET definition_json = ? "
        "WHERE schedule_id = ? AND definition_json = ?",
        (
            updated.model_dump_json(exclude_unset=True),
            definition.schedule_id,
            definition.model_dump_json(exclude_unset=True),
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("schedule definition changed before cursor advancement")
    return updated


def set_host_schedule_enabled(
    conn: Connection,
    definition: HostScheduleDefinition,
    *,
    enabled: bool,
    now: datetime,
) -> HostScheduleDefinition:
    if not conn.in_transaction:
        raise RuntimeError("schedule update must share the host transaction")
    if now.utcoffset() is None:
        raise ValueError("schedule update requires an aware timestamp")
    if definition.enabled == enabled:
        return definition
    if not enabled:
        next_launch = None
    elif definition.trigger_kind == "at":
        next_launch = definition.run_at
    else:
        next_launch = definition.recurring().next_launch(
            now=now, cluster_timezone=definition.timezone
        )
    updated = definition.model_copy(update={"enabled": enabled, "next_launch_at": next_launch})
    cursor = conn.execute(
        "UPDATE host_schedule_definitions SET definition_json = ? "
        "WHERE schedule_id = ? AND definition_json = ?",
        (
            updated.model_dump_json(exclude_unset=True),
            definition.schedule_id,
            definition.model_dump_json(exclude_unset=True),
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("schedule definition changed before state update")
    return updated


def _has_schema(conn: Connection) -> bool:
    return object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_schedule_definitions'"
        ).fetchone
    ) == (1,)


def _decode(row: object) -> HostScheduleDefinition:
    match row:
        case (int() as schedule_id, str() as payload):
            definition = HostScheduleDefinition.model_validate_json(payload)
            if definition.schedule_id != schedule_id:
                raise ValueError("schedule definition belongs to another schedule")
            return definition
        case _:
            raise ValueError("malformed host schedule definition")
