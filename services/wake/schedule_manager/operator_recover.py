from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.agents.incarnation.identity import parse_agent_uuid
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    advance_host_schedule,
    read_host_schedules,
)
from base.daemon.schedules.host_read import (
    advance_schedule_read,
    clear_schedule_configuration_error,
)
from base.daemon.schedules.host_read_store import (
    ScheduleOutcome,
    ScheduleReadUnavailableError,
    read_runtime_evidence,
    read_scope,
    record_schedule_admission,
    record_schedule_outcome,
)
from base.daemon.schedules.occurrence import (
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceTransition,
)
from base.daemon.schedules.sqlite_store import transition_occurrence
from base.db.sqlite.agent_migration import migrate_agent_db, migrate_host_db_legacy_owner_schema
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence
from base.native_process.process_control import ProcessControl
from services.wake.schedule_manager.run_custody import (
    SYSTEM_PROCESS_IDENTITY_CONTROL,
    ClaimReadState,
    GroupLiveness,
    OutcomeStatus,
    ProcessIdentityControl,
    inspect_outcome_file,
    observe_run_group,
    read_run_claim,
    schedule_run_location,
)

__all__ = [
    "RecoveredOccurrence",
    "RecoveryReport",
    "ScheduleRecoveryError",
    "recover_schedule_occurrences",
]


class ScheduleRecoveryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _DatabaseScope:
    kind: Literal["machine", "agent"]
    host: str | UUID
    generation: int
    custody: CustodyGate


@dataclass(frozen=True, slots=True)
class _PlannedRecovery:
    definition: HostScheduleDefinition
    occurrence: OccurrenceRecord
    outcome: ScheduleOutcome
    reason: str
    run_id: int
    advance_cursor: bool


@dataclass(frozen=True, slots=True)
class RecoveredOccurrence:
    schedule_id: int
    nominal_fire_at: str | None
    previous_state: str
    recorded_outcome: str | None
    reason: str
    advanced_to: str | None
    cleared_configuration_error: bool


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    scope: Literal["machine", "agent"]
    host: str
    dry_run: bool
    recovered: tuple[RecoveredOccurrence, ...]
    skipped: tuple[int, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "host": self.host,
            "dry_run": self.dry_run,
            "recovered": [
                {
                    "schedule_id": item.schedule_id,
                    "nominal_fire_at": item.nominal_fire_at,
                    "previous_state": item.previous_state,
                    "recorded_outcome": item.recorded_outcome,
                    "reason": item.reason,
                    "advanced_to": item.advanced_to,
                    "cleared_configuration_error": item.cleared_configuration_error,
                }
                for item in self.recovered
            ],
            "skipped": list(self.skipped),
        }


def _require_canonical_db(db_path: Path) -> Path:
    try:
        resolved = db_path.resolve(strict=True)
    except OSError as exc:
        raise ScheduleRecoveryError(f"database path does not exist: {db_path}") from exc
    if resolved != db_path or not resolved.is_file():
        raise ScheduleRecoveryError(f"database path must be a canonical regular file: {db_path}")
    return resolved


def _require_aware_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ScheduleRecoveryError("recovery timestamp must be timezone-aware")
    return now


def _has_table(conn: Connection, table_name: str) -> bool:
    return object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone
    ) == (1,)


def _read_scope(conn: Connection) -> _DatabaseScope:
    has_machine = _has_table(conn, "machine_schedule_scope")
    has_agent = _has_table(conn, "host_authority")
    if has_machine == has_agent:
        raise ScheduleRecoveryError(
            "database must contain exactly one of machine_schedule_scope or host_authority"
        )
    if has_machine:
        row = object_of(
            conn.execute(
                "SELECT cluster_id, node_id, paused FROM machine_schedule_scope WHERE singleton = 1"
            ).fetchone
        )
        match row:
            case (str() as cluster, str() as node_id, int() as paused) if cluster and node_id:
                if paused != 0:
                    raise ScheduleRecoveryError(f"machine schedule scope for {node_id!r} is paused")
                return _DatabaseScope(
                    kind="machine",
                    host=node_id,
                    generation=0,
                    custody=CustodyGate(is_host=True, frozen=False, host_generation=0),
                )
            case _:
                raise ScheduleRecoveryError("machine_schedule_scope is absent or malformed")
    row = object_of(
        conn.execute(
            "SELECT cluster_id, agent, generation, status FROM host_authority WHERE singleton = 1"
        ).fetchone
    )
    match row:
        case (str() as cluster, str() as raw_agent, int() as generation, str() as status) if (
            cluster and generation >= 0
        ):
            if status != "active":
                raise ScheduleRecoveryError(
                    f"agent authority status is {status!r}; recovery requires 'active'"
                )
            try:
                agent = parse_agent_uuid(UUID(raw_agent))
            except ValueError as exc:
                raise ScheduleRecoveryError("host_authority holds an invalid agent UUID") from exc
            return _DatabaseScope(
                kind="agent",
                host=agent,
                generation=generation,
                custody=CustodyGate(is_host=True, frozen=False, host_generation=generation),
            )
        case _:
            raise ScheduleRecoveryError("host_authority is absent or malformed")


def _read_non_completed(conn: Connection) -> dict[int, list[OccurrenceRecord]]:
    if not _has_table(conn, "schedule_occurrences"):
        return {}
    rows = object_sequence(
        conn.execute(
            "SELECT schedule_id, nominal_fire_at, state, host_generation "
            "FROM schedule_occurrences WHERE state <> ? ORDER BY schedule_id, nominal_fire_at",
            (OccurrenceState.COMPLETED.value,),
        ).fetchall()
    )
    grouped: dict[int, list[OccurrenceRecord]] = {}
    for row in rows:
        match row:
            case (str() as sid_text, str() as nominal, str() as state_text, int() as generation):
                try:
                    sid = int(sid_text)
                    key = OccurrenceKey.from_iso(sid_text, nominal)
                    record = OccurrenceRecord(key, OccurrenceState(state_text), generation)
                except ValueError as exc:
                    raise ScheduleRecoveryError(
                        f"malformed occurrence row for schedule {sid_text!r}: {exc}"
                    ) from exc
                grouped.setdefault(sid, []).append(record)
            case _:
                raise ScheduleRecoveryError("malformed schedule_occurrences row")
    return grouped


def _select_definitions(
    definitions: tuple[HostScheduleDefinition, ...],
    non_completed: dict[int, list[OccurrenceRecord]],
    *,
    schedule_ids: Collection[int] | None,
    all_unknown: bool,
) -> tuple[HostScheduleDefinition, ...]:
    by_id = {item.schedule_id: item for item in definitions}
    if schedule_ids is not None:
        if all_unknown or not schedule_ids:
            raise ScheduleRecoveryError("specify either --schedule-id or --all-unknown")
        selected: list[HostScheduleDefinition] = []
        seen: set[int] = set()
        for sid in schedule_ids:
            if sid in seen:
                continue
            seen.add(sid)
            defn = by_id.get(sid)
            if defn is None:
                raise ScheduleRecoveryError(
                    f"schedule {sid} not found in host_schedule_definitions"
                )
            selected.append(defn)
        return tuple(selected)
    if not all_unknown:
        raise ScheduleRecoveryError("specify either --schedule-id or --all-unknown")
    unknown_ids = {
        sid
        for sid, records in non_completed.items()
        if any(rec.state is OccurrenceState.EXECUTION_UNKNOWN for rec in records)
    }
    missing = unknown_ids - by_id.keys()
    if missing:
        raise ScheduleRecoveryError(
            f"execution_unknown occurrence(s) lack definition(s): {sorted(missing)}"
        )
    return tuple(by_id[sid] for sid in sorted(unknown_ids))


def _classify_occurrence(
    state_dir: Path,
    host_key: str | UUID,
    definition: HostScheduleDefinition,
    record: OccurrenceRecord,
    *,
    expected_generation: int,
    process_control: ProcessControl,
    identity_control: ProcessIdentityControl,
    force_failed: bool,
) -> _PlannedRecovery:
    if record.host_generation != expected_generation:
        raise ScheduleRecoveryError(
            f"schedule {definition.schedule_id} occurrence {record.key.nominal_fire_at_iso} "
            f"belongs to generation {record.host_generation}, active generation is {expected_generation}"
        )
    try:
        run_dir, run_id = schedule_run_location(
            state_dir, host_key, record.key, record.host_generation
        )
    except ValueError as exc:
        raise ScheduleRecoveryError(str(exc)) from exc

    reading = read_run_claim(run_dir, definition.schedule_id, run_id)
    if reading.state is ClaimReadState.UNREADABLE:
        raise ScheduleRecoveryError(
            f"schedule {definition.schedule_id} run claim is unreadable: {reading.detail}"
        )
    if reading.state is ClaimReadState.PRESENT and reading.claim is not None:
        obs = observe_run_group(
            reading.claim,
            process_control=process_control,
            identity_control=identity_control,
        )
        if obs.group is not GroupLiveness.EMPTY:
            raise ScheduleRecoveryError(
                f"schedule {definition.schedule_id} run group is not empty "
                f"({obs.group.value}): {obs.detail}"
            )

    outcome_status = inspect_outcome_file(run_dir / "outcome.json", expected_run_id=run_id)
    outcome, reason = _decide_outcome(
        definition.schedule_id,
        record,
        reading.state,
        has_member=reading.claim is not None and reading.claim.member is not None,
        outcome_status=outcome_status,
        run_id=run_id,
        force_failed=force_failed,
    )
    advance_cursor = definition.next_launch_at == record.key.nominal_fire_at
    return _PlannedRecovery(
        definition=definition,
        occurrence=record,
        outcome=outcome,
        reason=reason,
        run_id=run_id,
        advance_cursor=advance_cursor,
    )


def _decide_outcome(
    schedule_id: int,
    record: OccurrenceRecord,
    claim_state: ClaimReadState,
    *,
    has_member: bool,
    outcome_status: OutcomeStatus,
    run_id: int,
    force_failed: bool,
) -> tuple[ScheduleOutcome, str]:
    if outcome_status is OutcomeStatus.SUCCEEDED:
        return ScheduleOutcome.SUCCEEDED, "outcome_succeeded"
    if outcome_status is OutcomeStatus.FAILED:
        return ScheduleOutcome.FAILED, "outcome_failed"
    if (
        record.state is OccurrenceState.EXECUTION_UNKNOWN
        and outcome_status is OutcomeStatus.MISSING
        and claim_state is ClaimReadState.PRESENT
        and not has_member
    ):
        return ScheduleOutcome.FAILED, "startup_crash_no_member"
    if record.state is OccurrenceState.CLAIMED and claim_state is ClaimReadState.ABSENT:
        if not force_failed:
            raise ScheduleRecoveryError(
                f"schedule {schedule_id} is claimed with no run claim file (run_id={run_id}); "
                "ensure the host is stopped and re-run with --force-failed if aborted mid-launch"
            )
        return ScheduleOutcome.FAILED, "forced_failed_claimed_no_claim"
    if outcome_status is OutcomeStatus.TIMED_OUT:
        if not force_failed:
            raise ScheduleRecoveryError(
                f"schedule {schedule_id} timed out (run_id={run_id}); "
                "verify side effects and re-run with --force-failed"
            )
        return ScheduleOutcome.FAILED, "forced_failed_timed_out"
    if force_failed:
        return ScheduleOutcome.FAILED, "forced_failed_unknown"
    raise ScheduleRecoveryError(
        f"schedule {schedule_id} occurrence {record.key.nominal_fire_at_iso} is "
        f"{record.state.value} with {outcome_status.value} outcome (run_id={run_id}); "
        "verify process exit and re-run with --force-failed"
    )


def _plan_for_database(
    conn: Connection,
    state_dir: Path,
    *,
    schedule_ids: Collection[int] | None,
    all_unknown: bool,
    process_control: ProcessControl,
    identity_control: ProcessIdentityControl,
    force_failed: bool,
) -> tuple[_DatabaseScope, tuple[HostScheduleDefinition, ...], list[_PlannedRecovery], list[int]]:
    scope = _read_scope(conn)
    definitions = read_host_schedules(conn)
    non_completed = _read_non_completed(conn)
    selected = _select_definitions(
        definitions, non_completed, schedule_ids=schedule_ids, all_unknown=all_unknown
    )
    planned: list[_PlannedRecovery] = []
    no_occurrence: list[int] = []
    for defn in selected:
        records = non_completed.get(defn.schedule_id, [])
        if not records:
            no_occurrence.append(defn.schedule_id)
            continue
        for rec in records:
            planned.append(
                _classify_occurrence(
                    state_dir,
                    scope.host,
                    defn,
                    rec,
                    expected_generation=scope.generation,
                    process_control=process_control,
                    identity_control=identity_control,
                    force_failed=force_failed,
                )
            )
    return scope, selected, planned, no_occurrence


def _apply_plan(
    conn: Connection,
    scope: _DatabaseScope,
    planned: list[_PlannedRecovery],
    *,
    now: datetime,
) -> list[RecoveredOccurrence]:
    recovered: list[RecoveredOccurrence] = []
    has_read_store = read_scope(conn) is not None
    current_defs: dict[int, HostScheduleDefinition] = {}
    for item in planned:
        defn = current_defs.get(item.definition.schedule_id, item.definition)
        key = item.occurrence.key
        gen = item.occurrence.host_generation
        if has_read_store:
            if read_runtime_evidence(conn, key, gen) is None:
                record_schedule_admission(conn, key, gen, admitted_at=now)
            record_schedule_outcome(conn, key, gen, finished_at=now, outcome=item.outcome)
        trans = transition_occurrence(
            conn,
            item.occurrence,
            OccurrenceTransition.MARK_COMPLETED,
            scope.custody,
            expected_generation=gen,
        )
        if not trans.transitioned:
            raise ScheduleRecoveryError(
                f"schedule {defn.schedule_id} occurrence {key.nominal_fire_at_iso} "
                f"transition rejected: {trans.decision.reason}"
            )
        advanced_to: str | None = None
        if defn.next_launch_at == key.nominal_fire_at:
            updated = advance_host_schedule(conn, defn, finished_at=now)
            if has_read_store:
                advance_schedule_read(conn, defn, updated, key, gen, clear_error=True)
            current_defs[defn.schedule_id] = updated
            advanced_to = (
                None if updated.next_launch_at is None else updated.next_launch_at.isoformat()
            )
        recovered.append(
            RecoveredOccurrence(
                schedule_id=defn.schedule_id,
                nominal_fire_at=key.nominal_fire_at_iso,
                previous_state=item.occurrence.state.value,
                recorded_outcome=item.outcome.value,
                reason=item.reason,
                advanced_to=advanced_to,
                cleared_configuration_error=bool(has_read_store and item.advance_cursor),
            )
        )
    return recovered


def _preview_plan(
    conn: Connection,
    planned: list[_PlannedRecovery],
    no_occurrence: list[int],
    *,
    now: datetime,
) -> tuple[list[RecoveredOccurrence], list[int]]:
    recovered: list[RecoveredOccurrence] = []
    for item in planned:
        defn = item.definition
        advanced_to: str | None = None
        if item.advance_cursor and defn.next_launch_at is not None:
            if defn.trigger_kind == "at":
                advanced_to = None
            else:
                next_at = defn.recurring().next_launch(
                    now=max(defn.next_launch_at, now), cluster_timezone=defn.timezone
                )
                advanced_to = next_at.isoformat()
        recovered.append(
            RecoveredOccurrence(
                schedule_id=defn.schedule_id,
                nominal_fire_at=item.occurrence.key.nominal_fire_at_iso,
                previous_state=item.occurrence.state.value,
                recorded_outcome=item.outcome.value,
                reason=item.reason,
                advanced_to=advanced_to,
                cleared_configuration_error=bool(
                    read_scope(conn) is not None and item.advance_cursor
                ),
            )
        )
    return recovered, no_occurrence


def recover_schedule_occurrences(
    db_path: Path,
    *,
    now: datetime,
    process_control: ProcessControl,
    identity_control: ProcessIdentityControl = SYSTEM_PROCESS_IDENTITY_CONTROL,
    darwin: bool,
    schedule_ids: Collection[int] | None = None,
    all_unknown: bool = False,
    dry_run: bool = False,
    force_failed: bool = False,
    timeout_s: float = 5.0,
) -> RecoveryReport:
    checked_now = _require_aware_now(now)
    canonical_db = _require_canonical_db(db_path)
    state_dir = canonical_db.parent / "schedule-runs"
    try:
        if dry_run:
            with read_transaction(canonical_db, timeout_s=timeout_s) as conn:
                scope, _selected, planned, no_occurrence = _plan_for_database(
                    conn,
                    state_dir,
                    schedule_ids=schedule_ids,
                    all_unknown=all_unknown,
                    process_control=process_control,
                    identity_control=identity_control,
                    force_failed=force_failed,
                )
                recovered, skipped = _preview_plan(conn, planned, no_occurrence, now=checked_now)
            return RecoveryReport(
                scope=scope.kind,
                host=str(scope.host),
                dry_run=True,
                recovered=tuple(recovered),
                skipped=tuple(skipped),
            )
        with write_transaction(canonical_db, darwin=darwin, timeout_s=timeout_s) as conn:
            if _has_table(conn, "machine_schedule_scope"):
                _ = migrate_host_db_legacy_owner_schema(conn)
            else:
                _ = migrate_agent_db(conn)
            scope, selected, planned, no_occurrence = _plan_for_database(
                conn,
                state_dir,
                schedule_ids=schedule_ids,
                all_unknown=all_unknown,
                process_control=process_control,
                identity_control=identity_control,
                force_failed=force_failed,
            )
            recovered = _apply_plan(conn, scope, planned, now=checked_now)
            by_id = {item.schedule_id: item for item in selected}
            skipped: list[int] = []
            for sid in no_occurrence:
                if clear_schedule_configuration_error(conn, by_id[sid], observed_at=checked_now):
                    recovered.append(
                        RecoveredOccurrence(
                            schedule_id=sid,
                            nominal_fire_at=None,
                            previous_state="none",
                            recorded_outcome=None,
                            reason="cleared_configuration_error",
                            advanced_to=(
                                None
                                if (next_launch := by_id[sid].next_launch_at) is None
                                else next_launch.isoformat()
                            ),
                            cleared_configuration_error=True,
                        )
                    )
                else:
                    skipped.append(sid)
        return RecoveryReport(
            scope=scope.kind,
            host=str(scope.host),
            dry_run=False,
            recovered=tuple(recovered),
            skipped=tuple(skipped),
        )
    except ScheduleReadUnavailableError as exc:
        raise ScheduleRecoveryError(str(exc)) from exc
