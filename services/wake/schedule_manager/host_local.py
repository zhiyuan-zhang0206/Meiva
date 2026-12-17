import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from typing import Protocol
from uuid import UUID

from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    ScheduleWake,
    advance_host_schedule,
    read_host_schedule,
    read_host_schedules,
)
from base.daemon.schedules.host_read import (
    advance_schedule_read,
    record_schedule_configuration_error,
)
from base.daemon.schedules.host_read_store import (
    ScheduleOutcome,
    ScheduleReadUnavailableError,
    read_runtime_evidence,
    read_scope,
    record_schedule_admission,
    record_schedule_outcome,
)
from base.daemon.schedules.legacy_wake import generated_wake
from base.daemon.schedules.occurrence import (
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
)
from base.daemon.schedules.sqlite_store import read_occurrence
from base.daemon.schedules.sqlite_wake import prepare_wake_intent
from base.host.atomic_io import write_text_atomic
from base.native_process.process_control import ProcessControl
from services.wake.schedule_manager.gated_launch import (
    FixedScheduleLaunchRequest,
    GatedChildHandle,
    GatedOccurrenceDispatchResult,
    OccurrenceHostPort,
    dispatch_gated_occurrence,
)
from services.wake.schedule_manager.occurrence_consumer import settle_occurrence
from services.wake.schedule_manager.run_custody import (
    SYSTEM_PROCESS_IDENTITY_CONTROL,
    ClaimReadState,
    GroupLiveness,
    OutcomeStatus,
    inspect_outcome_file,
    observe_run_group,
    read_run_claim,
    schedule_run_location,
)

_log = logging.getLogger(__name__)

_RESERVED_ENV = frozenset({"PYTHONHOME", "PYTHONPATH"})


class HostScheduleConfigurationError(RuntimeError): ...


class HostScheduleHostPort[Host: UUID | str](OccurrenceHostPort[Host], Protocol):
    def schedule_state(self, host_key: Host, /) -> Path: ...

    def schedule_transaction(
        self, host_key: Host, /, *, write: bool
    ) -> AbstractContextManager[tuple[Connection, CustodyGate]]: ...


@dataclass(frozen=True, kw_only=True, slots=True)
class HostScheduleRunner[Host: UUID | str]:
    host: HostScheduleHostPort[Host]
    interpreter: Path
    source_root: Path
    launch_env: Mapping[str, str]
    now: Callable[[], datetime]
    process_control: ProcessControl
    permit_script: Callable[[Host, int, str], bool]
    preserve_unapproved: bool = False
    send_wake: Callable[[Host, OccurrenceKey, ScheduleWake], bool] | None = None
    effects_resolved: Callable[[OccurrenceKey], bool] | None = None
    register_script: (
        Callable[[Host, OccurrenceKey, int, int], AbstractContextManager[None]] | None
    ) = None
    resolve_secrets: Callable[[Host, int, tuple[str, ...]], Mapping[str, str]] | None = None
    _gate: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _active: set[Host] = field(default_factory=set, init=False, repr=False, compare=False)
    _blocked: dict[tuple[Host, int], str] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def run_due(self, host_key: Host, workspace: Path) -> tuple[GatedOccurrenceDispatchResult, ...]:
        with self._gate:
            if host_key in self._active:
                return ()
            self._active.add(host_key)
        try:
            with self.host.schedule_transaction(host_key, write=False) as (conn, authority):
                if not authority.is_host or authority.frozen:
                    return ()
                definitions = read_host_schedules(conn)
            return self._run_definitions(host_key, workspace, definitions)
        finally:
            with self._gate:
                self._active.remove(host_key)

    def is_drained(self, host_key: Host) -> bool:
        with self._gate:
            return host_key not in self._active

    def _run_definitions(
        self, host_key: Host, workspace: Path, definitions: tuple[HostScheduleDefinition, ...]
    ) -> tuple[GatedOccurrenceDispatchResult, ...]:
        results: list[GatedOccurrenceDispatchResult] = []
        for definition in definitions:
            if self.preserve_unapproved and not self.permit_script(
                host_key, definition.schedule_id, definition.approval_digest
            ):
                continue
            blocked_key = (host_key, definition.schedule_id)
            try:
                dispatched = self._run_one(host_key, workspace, definition)
            except HostScheduleConfigurationError as exc:
                if self._report_blocked(blocked_key, str(exc)):
                    self._record_configuration_error(host_key, definition)
                continue
            except ScheduleReadUnavailableError as exc:
                _ = self._report_blocked(blocked_key, str(exc))
                continue
            with self._gate:
                _ = self._blocked.pop(blocked_key, None)
            if dispatched is not None:
                results.append(dispatched)
        return tuple(results)

    def _record_configuration_error(
        self, host_key: Host, definition: HostScheduleDefinition
    ) -> None:
        with self.host.schedule_transaction(host_key, write=True) as (conn, authority):
            if authority.is_host and not authority.frozen:
                record_schedule_configuration_error(conn, definition, observed_at=self.now())

    def _report_blocked(self, key: tuple[Host, int], reason: str) -> bool:
        with self._gate:
            if self._blocked.get(key) == reason:
                return False
            self._blocked[key] = reason
        _log.warning("Host-local schedule %s for host %s is paused: %s", key[1], key[0], reason)
        return True

    def _run_one(
        self, host_key: Host, workspace: Path, definition: HostScheduleDefinition
    ) -> GatedOccurrenceDispatchResult | None:
        nominal = definition.next_launch_at
        now = self.now()
        if nominal is None or nominal > now:
            return None
        key = OccurrenceKey(str(definition.schedule_id), nominal)
        slot = self._admit_or_advance(host_key, definition, key, now)
        if slot is None:
            return None
        generation, existing = slot
        if definition.wake is not None:
            self._deliver_wake(host_key, definition, key)
            return None
        if existing is not None:
            if existing.host_generation == generation:
                self._recover(host_key, definition, existing)
            return None
        if generated_wake(definition.script) is not None:
            raise HostScheduleConfigurationError(
                "legacy generated wake needs a verified UUID target"
            )
        if not self.permit_script(host_key, definition.schedule_id, definition.approval_digest):
            raise HostScheduleConfigurationError(
                f"schedule {definition.schedule_id} lacks approval for its script digest"
            )
        request = self._request(host_key, workspace, definition, key, now, generation=generation)
        return self._dispatch_prepared_script(
            host_key, definition, key, request, advance_cursor=True
        )

    def prepare_run_now(
        self,
        host_key: Host,
        workspace: Path,
        schedule_id: int,
        *,
        trigger_at: datetime | None = None,
    ) -> tuple[HostScheduleDefinition, OccurrenceKey, FixedScheduleLaunchRequest[Host] | None]:
        with self.host.schedule_transaction(host_key, write=False) as (conn, authority):
            if not authority.is_host or authority.frozen:
                raise HostScheduleConfigurationError("schedule host is not writable")
            definition = read_host_schedule(conn, schedule_id)
            if definition is None:
                raise LookupError(f"Unknown schedule_id: {schedule_id}")
            generation = authority.host_generation
        if not self.permit_script(host_key, definition.schedule_id, definition.approval_digest):
            raise HostScheduleConfigurationError(
                f"schedule {definition.schedule_id} lacks approval for its script digest"
            )
        now = self.now()
        nominal = (trigger_at or now).astimezone(UTC)
        if definition.next_launch_at is not None and nominal == definition.next_launch_at:
            nominal = nominal + timedelta(microseconds=1)
        key = OccurrenceKey(str(definition.schedule_id), nominal)
        if definition.wake is not None:
            if self.send_wake is None or definition.secret_env_vars:
                raise HostScheduleConfigurationError("schedule wake delivery is unavailable")
            return definition, key, None
        if generated_wake(definition.script) is not None:
            raise HostScheduleConfigurationError(
                "legacy generated wake needs a verified UUID target"
            )
        request = self._request(host_key, workspace, definition, key, now, generation=generation)
        return definition, key, request

    def execute_run_now(
        self,
        host_key: Host,
        definition: HostScheduleDefinition,
        key: OccurrenceKey,
        request: FixedScheduleLaunchRequest[Host] | None,
    ) -> GatedOccurrenceDispatchResult | None:
        if request is None:
            self._deliver_wake(host_key, definition, key, advance_cursor=False)
            return None
        return self._dispatch_prepared_script(
            host_key, definition, key, request, advance_cursor=False
        )

    def run_now(
        self,
        host_key: Host,
        workspace: Path,
        schedule_id: int,
        *,
        trigger_at: datetime | None = None,
    ) -> GatedOccurrenceDispatchResult | None:
        definition, key, request = self.prepare_run_now(
            host_key, workspace, schedule_id, trigger_at=trigger_at
        )
        return self.execute_run_now(host_key, definition, key, request)

    def _dispatch_prepared_script(
        self,
        host_key: Host,
        definition: HostScheduleDefinition,
        key: OccurrenceKey,
        request: FixedScheduleLaunchRequest[Host],
        *,
        advance_cursor: bool,
    ) -> GatedOccurrenceDispatchResult:
        with ExitStack() as lifetime:

            def materialize(handle: GatedChildHandle) -> None:
                write_text_atomic(handle.work_dir / "run.py", definition.script, sync_file=True)
                if self.register_script is not None:
                    lifetime.enter_context(
                        self.register_script(
                            host_key, key, handle.claim_record.host_generation, handle.child.pid
                        )
                    )

            dispatched = dispatch_gated_occurrence(
                self.host,
                request,
                process_control=self.process_control,
                wait_timeout_s=float(definition.timeout_seconds),
                before_gate_release=materialize,
                effects_resolved=None
                if self.effects_resolved is None
                else lambda: self._effects_clear(key),
                before_settlement=lambda outcome: self._record_outcome(
                    host_key,
                    key,
                    0 if request.expected_generation is None else request.expected_generation,
                    outcome,
                ),
            )
        if advance_cursor:
            _ = self._admit_or_advance(host_key, definition, key, self.now())
        return dispatched

    def _deliver_wake(
        self,
        host_key: Host,
        definition: HostScheduleDefinition,
        key: OccurrenceKey,
        *,
        advance_cursor: bool = True,
    ) -> None:
        wake, send = definition.wake, self.send_wake
        if wake is None or send is None or definition.secret_env_vars:
            raise HostScheduleConfigurationError("schedule wake delivery is unavailable")
        approval = definition.approval_digest
        if not self.permit_script(host_key, definition.schedule_id, approval):
            raise HostScheduleConfigurationError(
                "schedule wake lacks approval for its destination and message"
            )
        with self.host.schedule_transaction(host_key, write=True) as (conn, custody):
            generation = prepare_wake_intent(
                conn, key, custody, approval_digest=approval, admitted_at=self.now()
            )
        if generation is None or not send(host_key, key, wake):
            return
        self._record_outcome(host_key, key, generation, ScheduleOutcome.SUCCEEDED)
        _ = settle_occurrence(
            self.host.occurrence_store(host_key, settle_while_frozen=True),
            key,
            expected_generation=generation,
            known_completed=True,
        )
        if advance_cursor:
            _ = self._admit_or_advance(host_key, definition, key, self.now())

    def _admit_or_advance(
        self,
        host_key: Host,
        definition: HostScheduleDefinition,
        key: OccurrenceKey,
        now: datetime,
    ) -> tuple[int, OccurrenceRecord | None] | None:
        with self.host.schedule_transaction(host_key, write=True) as (conn, authority):
            if not authority.is_host or authority.frozen:
                return None
            existing = read_occurrence(conn, key)
            generation = authority.host_generation
            if existing is not None:
                if existing.host_generation > generation:
                    raise ValueError("schedule occurrence is from an uncommitted host generation")
                if existing.state is OccurrenceState.COMPLETED:
                    current = read_host_schedule(conn, definition.schedule_id)
                    if (
                        current is None
                        or not current.enabled
                        or current.next_launch_at != key.nominal_fire_at
                    ):
                        return None
                    advanced = advance_host_schedule(conn, current, finished_at=now)
                    advance_schedule_read(conn, current, advanced, key, generation)
                    return None
            return generation, existing

    # meiva:note
    # Settle the cursor's open occurrence once no process of its run can still act: its claimed
    # group is empty, or it is `execution_unknown` with no claim (its launch gate was never
    # released). It then reaches a terminal outcome here, restart or not: success needs the
    # payload member and an ok outcome file, a timed-out outcome stays a timeout, everything else
    # is a failure. A live or unprovable group, an unreadable claim, or a `claimed` slot with no
    # claim (an interrupted launch, left to the operator recovery) stays open.
    def _recover(
        self, host_key: Host, definition: HostScheduleDefinition, existing: OccurrenceRecord
    ) -> None:
        if not self._effects_clear(existing.key):
            return
        state_dir, run_id = self._run_location(host_key, existing.key, existing.host_generation)
        reading = read_run_claim(state_dir, definition.schedule_id, run_id)
        if reading.state is ClaimReadState.UNREADABLE:
            return
        native_claim = reading.claim
        if native_claim is not None:
            ownership = observe_run_group(
                native_claim,
                process_control=self.process_control,
                identity_control=SYSTEM_PROCESS_IDENTITY_CONTROL,
            )
            if ownership.group is not GroupLiveness.EMPTY:
                return
        elif existing.state is not OccurrenceState.EXECUTION_UNKNOWN:
            return
        status = inspect_outcome_file(state_dir / "outcome.json", expected_run_id=run_id)
        if (
            status is OutcomeStatus.SUCCEEDED
            and native_claim is not None
            and native_claim.member is not None
        ):
            outcome = ScheduleOutcome.SUCCEEDED
        elif status is OutcomeStatus.TIMED_OUT:
            outcome = ScheduleOutcome.TIMEOUT
        else:
            outcome = ScheduleOutcome.FAILED
        self._record_recovered_outcome(host_key, existing, outcome)
        _ = settle_occurrence(
            self.host.occurrence_store(host_key, settle_while_frozen=True),
            existing.key,
            expected_generation=existing.host_generation,
            known_completed=True,
        )
        _ = self._admit_or_advance(host_key, definition, existing.key, self.now())

    def _record_recovered_outcome(
        self, host_key: Host, existing: OccurrenceRecord, outcome: ScheduleOutcome
    ) -> None:
        key, generation = existing.key, existing.host_generation
        with self.host.schedule_transaction(host_key, write=True) as (conn, authority):
            if not authority.is_host or authority.host_generation != generation:
                return
            if (
                read_scope(conn) is not None
                and read_runtime_evidence(conn, key, generation) is None
            ):
                record_schedule_admission(conn, key, generation, admitted_at=self.now())
            record_schedule_outcome(conn, key, generation, finished_at=self.now(), outcome=outcome)

    def _record_outcome(
        self, host_key: Host, key: OccurrenceKey, generation: int, outcome: ScheduleOutcome
    ) -> None:
        with self.host.schedule_transaction(host_key, write=True) as (conn, authority):
            if not authority.is_host or authority.host_generation != generation:
                return
            record_schedule_outcome(conn, key, generation, finished_at=self.now(), outcome=outcome)

    def _effects_clear(self, key: OccurrenceKey) -> bool:
        return self.effects_resolved is None or self.effects_resolved(key)

    def _run_location(
        self, host_key: Host, key: OccurrenceKey, generation: int
    ) -> tuple[Path, int]:
        try:
            return schedule_run_location(
                self.host.schedule_state(host_key), host_key, key, generation
            )
        except ValueError as exc:
            raise HostScheduleConfigurationError(str(exc)) from exc

    def _request(
        self,
        host_key: Host,
        workspace: Path,
        definition: HostScheduleDefinition,
        key: OccurrenceKey,
        now: datetime,
        *,
        generation: int,
    ) -> FixedScheduleLaunchRequest[Host]:
        if not workspace.is_absolute() or not self.interpreter.is_absolute():
            raise HostScheduleConfigurationError(
                "schedule workspace and interpreter must be absolute"
            )
        state_dir, run_id = self._run_location(host_key, key, generation)
        root = workspace.resolve(strict=True)
        work_dir = (
            root / "schedules" / key.schedule_id / state_dir.name
            if isinstance(host_key, UUID)
            else root / key.schedule_id
        )
        if work_dir.resolve() != work_dir:
            raise HostScheduleConfigurationError(
                "schedule run directory must belong to the workspace"
            )
        outcome_path = state_dir / "outcome.json"
        env = self._environment(host_key, definition, key)
        deadline = now + timedelta(seconds=definition.timeout_seconds)
        command_prefix = (
            str(self.interpreter),
            "-m",
            "services.wake.schedule_manager.runner",
            "--single-round",
            str(definition.schedule_id),
            str(run_id),
            str(definition.timeout_seconds),
            str(deadline.timestamp()),
            str(outcome_path),
        )
        return FixedScheduleLaunchRequest(
            host_key,
            key,
            definition.schedule_id,
            run_id,
            work_dir,
            command_prefix,
            env,
            deadline,
            outcome_path,
            expected_generation=generation,
            admitted_at=now,
        )

    def _environment(
        self, host_key: Host, definition: HostScheduleDefinition, key: OccurrenceKey
    ) -> Mapping[str, str]:
        env = dict(self.launch_env)
        if not env.get("MEIVA_HOME"):
            raise HostScheduleConfigurationError(
                "host schedule launch requires an explicit MEIVA_HOME"
            )
        names = definition.secret_env_vars
        if names:
            resolver = self.resolve_secrets
            if (
                resolver is None
                or _RESERVED_ENV.intersection(names)
                or any(name.startswith("MEIVA_") for name in names)
            ):
                raise HostScheduleConfigurationError(
                    "schedule secret environment cannot be resolved safely"
                )
            secrets = resolver(host_key, definition.schedule_id, names)
            if set(secrets) != set(names):
                raise HostScheduleConfigurationError("schedule secret environment is incomplete")
            env.update(secrets)
        _ = env.pop("MEIVA_AGENT_ID", None)
        _ = env.pop("MEIVA_HOST_AGENT_UUID", None)
        if isinstance(host_key, UUID):
            env["MEIVA_HOST_AGENT_UUID"] = str(host_key)
        env.update(
            PYTHONPATH=str(self.source_root),
            MEIVA_SCHEDULE_ID=key.schedule_id,
            MEIVA_SCHEDULED_FOR=key.nominal_fire_at_iso,
        )
        return env
