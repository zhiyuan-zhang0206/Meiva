import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from typing import Protocol
from uuid import UUID

from base.cluster.authority.peer_contract.authority import AuthorityState
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    advance_owner_schedule,
    read_owner_schedules,
)
from base.daemon.schedules.sqlite_store import read_occurrence
from base.host.atomic_io import write_text_atomic
from base.native_process.process_control import ProcessControl
from services.wake.schedule_manager.gated_launch import (
    AgentOccurrenceHostPort,
    FixedScheduleLaunchRequest,
    GatedChildHandle,
    GatedOccurrenceDispatchResult,
    dispatch_gated_occurrence,
    read_outcome_ok,
)
from services.wake.schedule_manager.occurrence_consumer import settle_occurrence
from services.wake.schedule_manager.run_custody import (
    SYSTEM_PROCESS_IDENTITY_CONTROL,
    GroupLiveness,
    observe_run_group,
    read_run_claim,
)

_log = logging.getLogger(__name__)

_RESERVED_ENV = frozenset(
    {
        "MEIVA_HOME",
        "MEIVA_AGENT_ID",
        "MEIVA_CONFIG_BOOT",
        "MEIVA_CONFIG_FETCH",
        "MEIVA_OWNER_AGENT_UUID",
        "MEIVA_SCHEDULE_ID",
        "MEIVA_SCHEDULED_FOR",
        "PYTHONHOME",
        "PYTHONPATH",
    }
)


class OwnerScheduleConfigurationError(RuntimeError): ...


class OwnerScheduleHostPort(AgentOccurrenceHostPort, Protocol):
    def agent_schedule_state(self, agent: UUID) -> Path: ...

    def local_turn_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[tuple[Connection, AuthorityState]]: ...


@dataclass(frozen=True, kw_only=True, slots=True)
class OwnerScheduleRunner:
    host: OwnerScheduleHostPort
    interpreter: Path
    launch_env: Mapping[str, str]
    now: Callable[[], datetime]
    process_control: ProcessControl
    permit_script: Callable[[UUID, int, str], bool]
    resolve_secrets: Callable[[UUID, tuple[str, ...]], Mapping[str, str]] | None = None
    _gate: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _active: set[UUID] = field(default_factory=set, init=False, repr=False, compare=False)
    _blocked: dict[tuple[UUID, int], str] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def run_due(self, agent: UUID, workspace: Path) -> tuple[GatedOccurrenceDispatchResult, ...]:
        with self._gate:
            if agent in self._active:
                return ()
            self._active.add(agent)
        try:
            with self.host.local_turn_transaction(agent, write=False) as (conn, authority):
                if not authority.writable:
                    return ()
                definitions = read_owner_schedules(conn)
            return self._run_definitions(agent, workspace, definitions)
        finally:
            with self._gate:
                self._active.remove(agent)

    def is_drained(self, agent: UUID) -> bool:
        with self._gate:
            return agent not in self._active

    def _run_definitions(
        self, agent: UUID, workspace: Path, definitions: tuple[OwnerScheduleDefinition, ...]
    ) -> tuple[GatedOccurrenceDispatchResult, ...]:
        results: list[GatedOccurrenceDispatchResult] = []
        for definition in definitions:
            blocked_key = (agent, definition.schedule_id)
            try:
                dispatched = self._run_one(agent, workspace, definition)
            except OwnerScheduleConfigurationError as exc:
                self._report_blocked(blocked_key, str(exc))
                continue
            with self._gate:
                _ = self._blocked.pop(blocked_key, None)
            if dispatched is not None:
                results.append(dispatched)
        return tuple(results)

    def _report_blocked(self, key: tuple[UUID, int], reason: str) -> None:
        with self._gate:
            if self._blocked.get(key) == reason:
                return
            self._blocked[key] = reason
        _log.warning("Owner-local schedule %s for agent %s is paused: %s", key[1], key[0], reason)

    def _run_one(
        self, agent: UUID, workspace: Path, definition: OwnerScheduleDefinition
    ) -> GatedOccurrenceDispatchResult | None:
        nominal = definition.next_launch_at
        now = self.now()
        if nominal is None or nominal > now:
            return None
        key = OccurrenceKey(str(definition.schedule_id), nominal)
        slot = self._admit_or_advance(agent, definition, key, now)
        if slot is None:
            return None
        generation, existing = slot
        if existing is not None:
            if existing.owner_generation == generation:
                self._recover(agent, definition, existing)
            return None
        if not self.permit_script(agent, definition.schedule_id, definition.script_digest):
            raise OwnerScheduleConfigurationError(
                f"schedule {definition.schedule_id} lacks approval for its script digest"
            )
        request = self._request(agent, workspace, definition, key, now, generation=generation)

        def materialize(handle: GatedChildHandle) -> None:
            write_text_atomic(handle.work_dir / "run.py", definition.script, sync_file=True)

        dispatched = dispatch_gated_occurrence(
            self.host,
            request,
            process_control=self.process_control,
            wait_timeout_s=float(definition.timeout_seconds),
            before_gate_release=materialize,
        )
        _ = self._admit_or_advance(agent, definition, key, self.now())
        return dispatched

    def _admit_or_advance(
        self,
        agent: UUID,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        now: datetime,
    ) -> tuple[int, OccurrenceRecord | None] | None:
        with self.host.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable:
                return None
            existing = read_occurrence(conn, key)
            generation = authority.placement.generation
            if existing is not None:
                if existing.owner_generation > generation:
                    raise ValueError("schedule occurrence is from an uncommitted owner generation")
                if existing.state is OccurrenceState.COMPLETED:
                    advance_owner_schedule(conn, definition, finished_at=now)
                    return None
            return generation, existing

    def _recover(
        self, agent: UUID, definition: OwnerScheduleDefinition, existing: OccurrenceRecord
    ) -> None:
        state_dir, run_id = self._run_location(agent, existing.key, existing.owner_generation)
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
        _ = settle_occurrence(
            self.host.occurrence_store(agent, settle_while_frozen=True),
            existing.key,
            expected_generation=existing.owner_generation,
            known_completed=True,
        )
        _ = self._admit_or_advance(agent, definition, existing.key, self.now())

    def _run_location(self, agent: UUID, key: OccurrenceKey, generation: int) -> tuple[Path, int]:
        identity = f"{agent}:{key.schedule_id}:{key.nominal_fire_at_iso}:{generation}"
        run_key = sha256(identity.encode("ascii")).hexdigest()
        directory = self.host.agent_schedule_state(agent) / run_key
        if directory.resolve() != directory:
            raise OwnerScheduleConfigurationError("schedule evidence path must belong to the owner")
        return directory, int(run_key[:15], 16) + 1

    def _request(
        self,
        agent: UUID,
        workspace: Path,
        definition: OwnerScheduleDefinition,
        key: OccurrenceKey,
        now: datetime,
        *,
        generation: int,
    ) -> FixedScheduleLaunchRequest:
        if not workspace.is_absolute() or not self.interpreter.is_absolute():
            raise OwnerScheduleConfigurationError(
                "schedule workspace and interpreter must be absolute"
            )
        state_dir, run_id = self._run_location(agent, key, generation)
        root = workspace.resolve(strict=True)
        work_dir = root / "schedules" / key.schedule_id / state_dir.name
        if work_dir.resolve() != work_dir:
            raise OwnerScheduleConfigurationError(
                "schedule run directory must belong to the workspace"
            )
        outcome_path = state_dir / "outcome.json"
        env = self._environment(agent, definition, key)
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
            agent,
            key,
            definition.schedule_id,
            run_id,
            work_dir,
            command_prefix,
            env,
            deadline,
            outcome_path,
            expected_generation=generation,
        )

    def _environment(
        self, agent: UUID, definition: OwnerScheduleDefinition, key: OccurrenceKey
    ) -> Mapping[str, str]:
        env = dict(self.launch_env)
        if not env.get("MEIVA_HOME"):
            raise OwnerScheduleConfigurationError(
                "owner schedule launch requires an explicit MEIVA_HOME"
            )
        names = definition.secret_env_vars
        if names:
            resolver = self.resolve_secrets
            if resolver is None or _RESERVED_ENV.intersection(names):
                raise OwnerScheduleConfigurationError(
                    "schedule secret environment cannot be resolved safely"
                )
            secrets = resolver(agent, names)
            if set(secrets) != set(names):
                raise OwnerScheduleConfigurationError("schedule secret environment is incomplete")
            env.update(secrets)
        _ = env.pop("MEIVA_AGENT_ID", None)
        env.update(
            MEIVA_CONFIG_FETCH="skip",
            MEIVA_OWNER_AGENT_UUID=str(agent),
            MEIVA_SCHEDULE_ID=key.schedule_id,
            MEIVA_SCHEDULED_FOR=key.nominal_fire_at_iso,
        )
        return env
