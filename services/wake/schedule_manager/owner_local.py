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

from base.daemon.schedules.legacy_wake import generated_wake
from base.daemon.schedules.occurrence import (
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
)
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    ScheduleWake,
    advance_owner_schedule,
    read_owner_schedule,
    read_owner_schedules,
)
from base.daemon.schedules.owner_read import (
    advance_schedule_read,
    record_schedule_configuration_error,
)
from base.daemon.schedules.owner_read_store import (
    ScheduleOutcome,
    ScheduleReadUnavailableError,
    record_schedule_outcome,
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
    read_outcome_ok,
)
from services.wake.schedule_manager.occurrence_consumer import settle_occurrence
from services.wake.schedule_manager.run_custody import (
    SYSTEM_PROCESS_IDENTITY_CONTROL,
    GroupLiveness,
    observe_run_group,
    read_run_claim,
    schedule_run_location,
)

_log = logging.getLogger(__name__)

_RESERVED_ENV = frozenset({"PYTHONHOME", "PYTHONPATH"})


class OwnerScheduleConfigurationError(RuntimeError): ...


class OwnerScheduleHostPort[Owner: UUID | str](OccurrenceHostPort[Owner], Protocol):
    def schedule_state(self, owner: Owner, /) -> Path: ...

    def schedule_transaction(
        self, owner: Owner, /, *, write: bool
    ) -> AbstractContextManager[tuple[Connection, CustodyGate]]: ...


@dataclass(frozen=True, kw_only=True, slots=True)
class OwnerScheduleRunner[Owner: UUID | str]:
    host: OwnerScheduleHostPort[Owner]
    interpreter: Path
    launch_env: Mapping[str, str]
    now: Callable[[], datetime]
    process_control: ProcessControl
    permit_script: Callable[[Owner, int, str], bool]
    preserve_unapproved: bool = False
    send_wake: Callable[[Owner, OccurrenceKey, ScheduleWake], bool] | None = None
    effects_resolved: Callable[[OccurrenceKey], bool] | None = None
    register_script: (
        Callable[[Owner, OccurrenceKey, int, int], AbstractContextManager[None]] | None
    ) = None
    resolve_secrets: Callable[[Owner, int, tuple[str, ...]], Mapping[str, str]] | None = None
    _gate: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _active: set[Owner] = field(default_factory=set, init=False, repr=False, compare=False)
    _blocked: dict[tuple[Owner, int], str] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def run_due(self, owner: Owner, workspace: Path) -> tuple[GatedOccurrenceDispatchResult, ...]:
        with self._gate:
            if owner in self._active:
                return ()
            self._active.add(owner)
        try:
            with self.host.schedule_transaction(owner, write=False) as (conn, authority):
                if not authority.is_owner or authority.frozen:
                    return ()
                definitions = read_owner_schedules(conn)
            return self._run_definitions(owner, workspace, definitions)
        finally:
            with self._gate:
                self._active.remove(owner)

    def is_drained(self, owner: Owner) -> bool:
        with self._gate:
            return owner not in self._active

    def _run_definitions(
        self, owner: Owner, workspace: Path, definitions: tuple[OwnerScheduleDefinition, ...]
    ) -> tuple[GatedOccurrenceDispatchResult, ...]:
        results: list[GatedOccurrenceDispatchResult] = []
        for definition in definitions:
            if self.preserve_unapproved and not self.permit_script(
                owner, definition.schedule_id, definition.approval_digest
            ):
                continue
            blocked_key = (owner, definition.schedule_id)
            try:
                dispatched = self._run_one(owner, workspace, definition)
            except OwnerScheduleConfigurationError as exc:
                if self._report_blocked(blocked_key, str(exc)):
                    self._record_configuration_error(owner, definition)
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
        self, owner: Owner, definition: OwnerScheduleDefinition
    ) -> None:
        with self.host.schedule_transaction(owner, write=True) as (conn, authority):
            if authority.is_owner and not authority.frozen:
                record_schedule_configuration_error(conn, definition, observed_at=self.now())

    def _report_blocked(self, key: tuple[Owner, int], reason: str) -> bool:
        with self._gate:
            if self._blocked.get(key) == reason:
                return False
            self._blocked[key] = reason
        _log.warning("Owner-local schedule %s for owner %s is paused: %s", key[1], key[0], reason)
        return True

    def _run_one(
        self, owner: Owner, workspace: Path, definition: OwnerScheduleDefinition
    ) -> GatedOccurrenceDispatchResult | None:
        nominal = definition.next_launch_at
        now = self.now()
        if nominal is None or nominal > now:
            return None
        key = OccurrenceKey(str(definition.schedule_id), nominal)
        slot = self._admit_or_advance(owner, definition, key, now)
        if slot is None:
            return None
        generation, existing = slot
        if definition.wake is not None:
            self._deliver_wake(owner, definition, key)
            return None
        if existing is not None:
            if existing.owner_generation == generation:
                self._recover(owner, definition, existing)
            return None
        if generated_wake(definition.script) is not None:
            raise OwnerScheduleConfigurationError(
                "legacy generated wake needs a verified UUID target"
            )
        if not self.permit_script(owner, definition.schedule_id, definition.approval_digest):
            raise OwnerScheduleConfigurationError(
                f"schedule {definition.schedule_id} lacks approval for its script digest"
            )
        request = self._request(owner, workspace, definition, key, now, generation=generation)
        return self._dispatch_prepared_script(owner, definition, key, request, advance_cursor=True)

    def prepare_run_now(
        self,
        owner: Owner,
        workspace: Path,
        schedule_id: int,
        *,
        trigger_at: datetime | None = None,
    ) -> tuple[OwnerScheduleDefinition, OccurrenceKey, FixedScheduleLaunchRequest[Owner] | None]:
        with self.host.schedule_transaction(owner, write=False) as (conn, authority):
            if not authority.is_owner or authority.frozen:
                raise OwnerScheduleConfigurationError("schedule host is not writable")
            definition = read_owner_schedule(conn, schedule_id)
            if definition is None:
                raise LookupError(f"Unknown schedule_id: {schedule_id}")
            generation = authority.owner_generation
        if not self.permit_script(owner, definition.schedule_id, definition.approval_digest):
            raise OwnerScheduleConfigurationError(
                f"schedule {definition.schedule_id} lacks approval for its script digest"
            )
        now = self.now()
        nominal = (trigger_at or now).astimezone(UTC)
        if definition.next_launch_at is not None and nominal == definition.next_launch_at:
            nominal = nominal + timedelta(microseconds=1)
        key = OccurrenceKey(str(definition.schedule_id), nominal)
        if definition.wake is not None:
            if self.send_wake is None or definition.secret_env_vars:
                raise OwnerScheduleConfigurationError("schedule wake delivery is unavailable")
            return definition, key, None
        if generated_wake(definition.script) is not None:
            raise OwnerScheduleConfigurationError(
                "legacy generated wake needs a verified UUID target"
            )
        request = self._request(owner, workspace, definition, key, now, generation=generation)
        return definition, key, request

    def execute_run_now(
        self,
        owner: Owner,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        request: FixedScheduleLaunchRequest[Owner] | None,
    ) -> GatedOccurrenceDispatchResult | None:
        if request is None:
            self._deliver_wake(owner, definition, key, advance_cursor=False)
            return None
        return self._dispatch_prepared_script(owner, definition, key, request, advance_cursor=False)

    def run_now(
        self,
        owner: Owner,
        workspace: Path,
        schedule_id: int,
        *,
        trigger_at: datetime | None = None,
    ) -> GatedOccurrenceDispatchResult | None:
        definition, key, request = self.prepare_run_now(
            owner, workspace, schedule_id, trigger_at=trigger_at
        )
        return self.execute_run_now(owner, definition, key, request)

    def _dispatch_prepared_script(
        self,
        owner: Owner,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        request: FixedScheduleLaunchRequest[Owner],
        *,
        advance_cursor: bool,
    ) -> GatedOccurrenceDispatchResult:
        with ExitStack() as lifetime:

            def materialize(handle: GatedChildHandle) -> None:
                write_text_atomic(handle.work_dir / "run.py", definition.script, sync_file=True)
                if self.register_script is not None:
                    lifetime.enter_context(
                        self.register_script(
                            owner, key, handle.claim_record.owner_generation, handle.child.pid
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
                    owner,
                    key,
                    0 if request.expected_generation is None else request.expected_generation,
                    outcome,
                ),
            )
        if advance_cursor:
            _ = self._admit_or_advance(owner, definition, key, self.now())
        return dispatched

    def _deliver_wake(
        self,
        owner: Owner,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        *,
        advance_cursor: bool = True,
    ) -> None:
        wake, send = definition.wake, self.send_wake
        if wake is None or send is None or definition.secret_env_vars:
            raise OwnerScheduleConfigurationError("schedule wake delivery is unavailable")
        approval = definition.approval_digest
        if not self.permit_script(owner, definition.schedule_id, approval):
            raise OwnerScheduleConfigurationError(
                "schedule wake lacks approval for its destination and message"
            )
        with self.host.schedule_transaction(owner, write=True) as (conn, custody):
            generation = prepare_wake_intent(
                conn, key, custody, approval_digest=approval, admitted_at=self.now()
            )
        if generation is None or not send(owner, key, wake):
            return
        self._record_outcome(owner, key, generation, ScheduleOutcome.SUCCEEDED)
        _ = settle_occurrence(
            self.host.occurrence_store(owner, settle_while_frozen=True),
            key,
            expected_generation=generation,
            known_completed=True,
        )
        if advance_cursor:
            _ = self._admit_or_advance(owner, definition, key, self.now())

    def _admit_or_advance(
        self,
        owner: Owner,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        now: datetime,
    ) -> tuple[int, OccurrenceRecord | None] | None:
        with self.host.schedule_transaction(owner, write=True) as (conn, authority):
            if not authority.is_owner or authority.frozen:
                return None
            existing = read_occurrence(conn, key)
            generation = authority.owner_generation
            if existing is not None:
                if existing.owner_generation > generation:
                    raise ValueError("schedule occurrence is from an uncommitted owner generation")
                if existing.state is OccurrenceState.COMPLETED:
                    current = read_owner_schedule(conn, definition.schedule_id)
                    if (
                        current is None
                        or not current.enabled
                        or current.next_launch_at != key.nominal_fire_at
                    ):
                        return None
                    advanced = advance_owner_schedule(conn, current, finished_at=now)
                    advance_schedule_read(conn, current, advanced, key, generation)
                    return None
            return generation, existing

    def _recover(
        self, owner: Owner, definition: OwnerScheduleDefinition, existing: OccurrenceRecord
    ) -> None:
        if not self._effects_clear(existing.key):
            return
        state_dir, run_id = self._run_location(owner, existing.key, existing.owner_generation)
        if not read_outcome_ok(state_dir / "outcome.json", expected_run_id=run_id):
            return
        native_claim = read_run_claim(state_dir, definition.schedule_id, run_id).claim
        if native_claim is None or native_claim.member is None:
            return
        ownership = observe_run_group(
            native_claim,
            process_control=self.process_control,
            identity_control=SYSTEM_PROCESS_IDENTITY_CONTROL,
        )
        if ownership.group is not GroupLiveness.EMPTY:
            return
        self._record_outcome(
            owner, existing.key, existing.owner_generation, ScheduleOutcome.SUCCEEDED
        )
        _ = settle_occurrence(
            self.host.occurrence_store(owner, settle_while_frozen=True),
            existing.key,
            expected_generation=existing.owner_generation,
            known_completed=True,
        )
        _ = self._admit_or_advance(owner, definition, existing.key, self.now())

    def _record_outcome(
        self, owner: Owner, key: OccurrenceKey, generation: int, outcome: ScheduleOutcome
    ) -> None:
        with self.host.schedule_transaction(owner, write=True) as (conn, authority):
            if not authority.is_owner or authority.owner_generation != generation:
                return
            record_schedule_outcome(conn, key, generation, finished_at=self.now(), outcome=outcome)

    def _effects_clear(self, key: OccurrenceKey) -> bool:
        return self.effects_resolved is None or self.effects_resolved(key)

    def _run_location(self, owner: Owner, key: OccurrenceKey, generation: int) -> tuple[Path, int]:
        try:
            return schedule_run_location(self.host.schedule_state(owner), owner, key, generation)
        except ValueError as exc:
            raise OwnerScheduleConfigurationError(str(exc)) from exc

    def _request(
        self,
        owner: Owner,
        workspace: Path,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        now: datetime,
        *,
        generation: int,
    ) -> FixedScheduleLaunchRequest[Owner]:
        if not workspace.is_absolute() or not self.interpreter.is_absolute():
            raise OwnerScheduleConfigurationError(
                "schedule workspace and interpreter must be absolute"
            )
        state_dir, run_id = self._run_location(owner, key, generation)
        root = workspace.resolve(strict=True)
        work_dir = (
            root / "schedules" / key.schedule_id / state_dir.name
            if isinstance(owner, UUID)
            else root / key.schedule_id
        )
        if work_dir.resolve() != work_dir:
            raise OwnerScheduleConfigurationError(
                "schedule run directory must belong to the workspace"
            )
        outcome_path = state_dir / "outcome.json"
        env = self._environment(owner, definition, key)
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
            owner,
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
        self, owner: Owner, definition: OwnerScheduleDefinition, key: OccurrenceKey
    ) -> Mapping[str, str]:
        env = dict(self.launch_env)
        if not env.get("MEIVA_HOME"):
            raise OwnerScheduleConfigurationError(
                "owner schedule launch requires an explicit MEIVA_HOME"
            )
        names = definition.secret_env_vars
        if names:
            resolver = self.resolve_secrets
            if (
                resolver is None
                or _RESERVED_ENV.intersection(names)
                or any(name.startswith("MEIVA_") for name in names)
            ):
                raise OwnerScheduleConfigurationError(
                    "schedule secret environment cannot be resolved safely"
                )
            secrets = resolver(owner, definition.schedule_id, names)
            if set(secrets) != set(names):
                raise OwnerScheduleConfigurationError("schedule secret environment is incomplete")
            env.update(secrets)
        _ = env.pop("MEIVA_AGENT_ID", None)
        _ = env.pop("MEIVA_OWNER_AGENT_UUID", None)
        if isinstance(owner, UUID):
            env["MEIVA_OWNER_AGENT_UUID"] = str(owner)
        env.update(
            MEIVA_CONFIG_FETCH="skip",
            MEIVA_SCHEDULE_ID=key.schedule_id,
            MEIVA_SCHEDULED_FOR=key.nominal_fire_at_iso,
        )
        return env
