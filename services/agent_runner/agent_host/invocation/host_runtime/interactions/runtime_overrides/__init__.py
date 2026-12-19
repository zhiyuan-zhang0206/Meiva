import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, AsyncExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from base.agents.context import HostedContext
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import InboundRequest, NotCurrentHostError
from base.agents.messages.timestamp_policy import TimestampSource
from base.agents.runtime_events.host_provider_writer import provider_writer_pending
from base.api_contracts.agent_contract import DEFAULT_HARNESS, Harness, is_built_in
from base.clock import Clock
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from base.host.private_storage import open_private_file
from base.lm.harness import HarnessQuotaExhaustedError
from base.lm.harness.session import BackgroundItem
from base.log import logger
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_harness_proofs import (
    HostHarnessProofs,
)
from services.agent_runner.agent_host.invocation.external.host_record import consumed_record_inputs
from services.agent_runner.agent_host.invocation.external.host_residents import CliTurnObserver
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalWrites,
    HostScopeCheck,
    PreviousTurn,
    QuotaWarningNote,
    SenderLookup,
    client_owned_home,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_completed,
    latest_completed_for_harness,
    latest_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.context_window import ContextUsageStore
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow

from ....external.host_projection import ExternalRecordSource
from ....external.host_projection_reads import (
    LiveReplyReader,
    projection_sources,
    runtime_projection,
)
from ...capabilities.user.contracts import (
    PendingHarnessRestart,
    QuotaFallbackEntry,
    QuotaTransition,
    StoredRuntimePin,
    UserConfigure,
)
from ...capabilities.user.contracts import user_json as json_response
from ...config import AgentConfig, HostConfig, StrictJSON
from ...peer.user_activity import WorkerIdentity
from ...peer.user_wire import LiveHostModel
from .handoff import compose_handoff as compose_handoff
from .handoff import prepare_handoff as prepare_handoff
from .handoff import record_handoff, switch_handoff, user_pin


@dataclass(frozen=True, slots=True)
class _Saved:
    pin: StoredRuntimePin | None
    switched: bool
    restart: PendingHarnessRestart | None = None


class _QueuedRuntime(StrictJSON):
    pin: StoredRuntimePin | None
    restart: PendingHarnessRestart


_STORED_PIN: TypeAdapter[StoredRuntimePin | _QueuedRuntime] = TypeAdapter(
    StoredRuntimePin | _QueuedRuntime
)


class RuntimeConflictError(ValueError): ...


def _entry(config: HostConfig, base: AgentConfig, harness: Harness) -> AgentConfig:
    if harness is base.harness:
        return base
    if config.executable_for(harness) is None:
        raise ValueError("Harness switching requires a configured executable for the target")
    return AgentConfig.model_validate(
        {
            **base.model_dump(),
            "harness": harness,
            "codex_workspace_tools": False,
            "meiva_harness": None,
            "external_handoff": None,
            "reasoning_effort": None,
        }
    )


def _ensure_overrides_schema(conn: Connection) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_runtime_overrides (
            agent TEXT PRIMARY KEY,
            pin TEXT,
            switched INTEGER NOT NULL CHECK (switched IN (0, 1))
        ) STRICT
    """)


class RuntimeStore:
    def __init__(
        self,
        writes: HostLocalWrites,
        config: HostConfig,
        *,
        meiva_database: Callable[[UUID], Path | None] | None = None,
    ) -> None:
        self.writes = writes
        self.config = config
        self.meiva_database = meiva_database
        self.database = writes.node.host_db.with_name("runtime-overrides.sqlite3")
        self.entries = {entry.agent: entry for entry in config.agents}
        self.saved: dict[UUID, _Saved] = {}
        self.running: Callable[[UUID], int | None] | None = None

    def load(self) -> HostConfig:
        node = self.writes.node
        os.close(open_private_file(str(self.database), os.O_RDWR | os.O_CREAT))
        with node.commit_gate, self._write() as conn:
            _ensure_overrides_schema(conn)
            cursor = conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides")
            rows = TypeAdapter(list[tuple[str, str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        for agent, pin, switched in rows:
            stored = None if pin is None else _STORED_PIN.validate_json(pin)
            self.saved[UUID(agent)] = (
                _Saved(stored.pin, bool(switched), stored.restart)
                if isinstance(stored, _QueuedRuntime)
                else _Saved(stored, bool(switched))
            )
        return self.config.model_copy(
            update={
                "agents": [self._resume_entry(entry) for entry in self.config.agents],
            }
        )

    def _resume_entry(self, entry: AgentConfig) -> AgentConfig:
        saved = self.saved.get(entry.agent)
        if saved is None or not saved.switched or not entry.activate:
            return entry
        node = self.writes.node
        database = node.agent_state_dir / str(entry.agent) / "agent.db"
        if database.resolve() != database:
            raise ValueError("Agent runtime database must belong to the locked Host home")
        if not database.is_file():
            return entry
        with node.commit_gate, read_transaction(database, timeout_s=node.timeout_s) as conn:
            if client_owned_home(conn) or not has_turn_schema(conn):
                return entry
            previous = latest_completed(conn)
        if previous is None or previous.result is None:
            return entry
        handoff = entry.external_handoff
        if is_built_in(previous.result.harness) or (
            handoff is not None and handoff.matches_result(previous.result)
        ):
            return entry
        return _entry(self.config, entry, Harness(previous.result.harness))

    def previous_in(self, agent: UUID, harness: Harness) -> HostTurnResult | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            previous = latest_completed_for_harness(conn, harness.value)
        return None if previous is None else previous.result

    def effective(self, agent: UUID, pin: StoredRuntimePin | None) -> AgentConfig:
        base = self.entries[agent]
        if pin is None:
            return base
        harness = pin.harness or base.harness
        updates = {"model": pin.model, "reasoning_effort": pin.reasoning_effort}
        if is_built_in(harness):
            return AgentConfig.model_validate(
                {
                    **base.model_dump(),
                    **updates,
                    "harness": harness,
                    "meiva_harness": base.meiva_harness or base.meiva_harness_fallback,
                    "meiva_harness_fallback": None,
                    "external_handoff": None,
                    "codex_workspace_tools": False,
                }
            )
        entry = _entry(self.config, base, harness)
        return AgentConfig.model_validate({**entry.model_dump(), **updates})

    def _write(self) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return write_transaction(self.database, darwin=node.darwin, timeout_s=node.timeout_s)

    def check_idle(self, agent: UUID, *, check_writer: bool = False) -> None:
        if self.running is not None and self.running(agent) is not None:
            raise RuntimeConflictError("Agent has a running or unresolved turn")
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Agent has no writable local placement")
            if client_owned_home(conn):
                raise RuntimeConflictError("The current session is owned by the attached client")
            latest = latest_turn(conn) if has_turn_schema(conn) else None
            if latest is not None and latest.status in (
                HostTurnStatus.RUNNING,
                HostTurnStatus.RECONCILIATION_REQUIRED,
            ):
                raise RuntimeConflictError("Agent has a running or unresolved turn")
            if check_writer and provider_writer_pending(conn):
                raise RuntimeConflictError("Agent still has a retained provider writer")

    def pin(self, agent: UUID) -> StoredRuntimePin | None:
        saved = self.saved.get(agent)
        return None if saved is None else saved.pin

    def pending(self, agent: UUID) -> PendingHarnessRestart | None:
        saved = self.saved.get(agent)
        return None if saved is None else saved.restart

    def queue_restart(self, agent: UUID, restart: PendingHarnessRestart) -> None:
        if self.pending(agent) is not None:
            raise RuntimeConflictError("A harness restart is already queued")
        self.save(agent, self.pin(agent), switched=False, restart=restart)

    def save(
        self,
        agent: UUID,
        pin: StoredRuntimePin | None,
        *,
        switched: bool,
        restart: PendingHarnessRestart | None = None,
    ) -> None:
        previous = self.saved.get(agent)
        switched = switched or (previous is not None and previous.switched)
        payload = (
            _QueuedRuntime(pin=pin, restart=restart).model_dump_json()
            if restart is not None
            else None
            if pin is None
            else pin.model_dump_json()
        )
        with self.writes.node.commit_gate, self._write() as conn:
            _ensure_overrides_schema(conn)
            if pin is None and not switched and restart is None:
                _ = conn.execute(
                    "DELETE FROM host_runtime_overrides WHERE agent = ?", (str(agent),)
                )
            else:
                _ = conn.execute(
                    """
                    INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, ?, ?)
                    ON CONFLICT(agent) DO UPDATE SET pin = excluded.pin, switched = excluded.switched
                """,
                    (str(agent), payload, int(switched)),
                )
        self.saved[agent] = _Saved(pin, switched, restart)


@dataclass(slots=True)
class _Revision:
    adapter: HostHarnessAdapter
    stop: asyncio.Event
    ready: asyncio.Event


class RuntimeQuota(Protocol):
    async def record_fault(self, harness: Harness, error: HarnessQuotaExhaustedError) -> None: ...

    async def admit(self, agent: UUID, harness: Harness) -> bool: ...
    async def warn(
        self, agent: UUID, harness: Harness, inbox_id: int
    ) -> tuple[QuotaWarningNote, ...]: ...

    def can_steer(self, agent: UUID, harness: Harness) -> bool: ...
    def can_retry(self, agent: UUID, harness: Harness) -> bool: ...


class RuntimeHarnesses:
    def __init__(
        self,
        store: RuntimeStore,
        initial: HostHarnessAdapter,
        settings: dict[UUID, HostHarnessConfig],
        make_settings: Callable[[AgentConfig], HostHarnessConfig],
        make_adapter: Callable[[Mapping[UUID, HostHarnessConfig]], HostHarnessAdapter],
        tasks: asyncio.TaskGroup,
        clock: Clock,
    ) -> None:
        self.store, self.initial, self.settings = store, initial, settings
        self.make_settings, self.make_adapter = make_settings, make_adapter
        self.tasks = tasks
        self.prepare_meiva_harness: Callable[[AgentConfig], bool] | None = None
        self.clock = clock
        self.live_turn_reply: LiveReplyReader | None = None
        self.projection = runtime_projection(
            store.writes,
            self._projection_source,
            self.read_reply,
            clock.now,
            live_reply=self._live_reply,
            meiva_database=store.meiva_database,
        )
        self.notify_handoff: Callable[[UUID], None] | None = None
        self.sender_lookup: SenderLookup | None = None
        self.standing_context: Callable[[UUID], HostedContext] | None = None
        self.quota: RuntimeQuota | None = None
        self._warning_claims: dict[UUID, tuple[Harness, int]] = {}
        self.revisions: dict[UUID, _Revision] = {}
        # Told of each turn a CLI ran by itself once it is on the timeline (`HostResidents`).
        self.cli_turn_observers: list[CliTurnObserver] = []
        self.locks: dict[UUID, asyncio.Lock] = {}
        self.models = {
            agent: model
            for agent, profile in settings.items()
            if (model := _model(profile)) is not None
        }
        for agent in settings:
            pin = self.store.pin(agent)
            if pin is not None and is_built_in(pin.harness) and pin.model is not None:
                self.models[agent] = LiveHostModel(
                    model=pin.model, reasoning_effort=pin.reasoning_effort
                )

    def register_birth(self, entry: AgentConfig, settings: HostHarnessConfig) -> None:
        agent = entry.agent
        self.initial.register_birth(agent, settings)
        self.store.entries[agent] = entry
        self.settings[agent] = settings
        if (model := _model(settings)) is not None:
            self.models[agent] = model

    def active_harness(self, agent: UUID) -> Harness | None:
        pin = self.store.pin(agent)
        if pin is not None and pin.harness is not None:
            return pin.harness
        profile = self.settings.get(agent)
        if profile is not None:
            return profile.harness
        entry = self.store.entries.get(agent)
        return None if entry is None else entry.harness

    def _adapter(self, agent: UUID) -> HostHarnessAdapter:
        revision = self.revisions.get(agent)
        return self.initial if revision is None else revision.adapter

    def _record_profile(self, agent: UUID, harness: str) -> HostHarnessConfig | None:
        profile = self.settings.get(agent)
        if profile is not None and profile.record_provider_home(harness) is not None:
            return profile
        if self.store.saved.get(agent) is None:
            return profile
        base = self.store.entries[agent]
        return self.make_settings(_entry(self.store.config, base, Harness(harness)))

    def _projection_source(self, agent: UUID, harness: str) -> ExternalRecordSource | None:
        profile = self._record_profile(agent, harness)
        return None if profile is None else projection_sources(profile).get(harness)

    async def _live_reply(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        authorize: HostScopeCheck | None = None,
    ) -> str | None:
        reader = self.live_turn_reply
        if reader is None:
            raise LookupError("Host delivery loop is not bound to the runtime")
        return await reader(agent, inbox_id, authorize=authorize)

    def _proof_profile(self, agent: UUID, result: HostTurnResult) -> HostHarnessConfig:
        profile = self.settings.get(agent)
        saved = self.store.saved.get(agent)
        if profile is not None and (
            saved is None or profile.record_provider_home(result.harness) is not None
        ):
            return profile
        base = self.store.entries[agent]
        return self.make_settings(_entry(self.store.config, base, Harness(result.harness)))

    def _proofs(self, agent: UUID, result: HostTurnResult | None = None) -> HostHarnessProofs:
        if result is not None:
            profile = self._proof_profile(agent, result)
        else:
            profile = self.settings.get(agent)
            if profile is None:
                base = self.store.entries[agent]
                profile = self.make_settings(base)
        return HostHarnessProofs({agent: profile}, self.store.writes, clock=self.clock)

    async def read_reply(self, agent: UUID, result: HostTurnResult) -> str:
        return await self._proofs(agent, result).read_reply(agent, result)

    def read_work_steps(
        self, agent: UUID, result: HostTurnResult, key: str
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        return self._proofs(agent, result).read_work_steps(agent, result, key)

    def read_input_timestamp(self, agent: UUID, result: HostTurnResult, key: str) -> str | None:
        return self._proofs(agent, result).read_input_timestamp(agent, result, key)

    def recover_startup(self, agent: UUID) -> bool:
        return self._adapter(agent).recover_startup(agent)

    async def isolate_writer(self, agent: UUID) -> bool:
        return await self._adapter(agent).isolate_writer(agent)

    def isolate_startup_writer(self, agent: UUID) -> bool:
        return self._adapter(agent).isolate_startup_writer(agent)

    async def reconcile_agy_turn(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        user: str,
        decided_at: datetime,
        session_id: str | None = None,
        dry_run: bool = False,
    ) -> tuple[HostTurnRecord, str]:
        return await self._adapter(agent).reconcile_agy_turn(
            agent,
            inbox_id,
            user=user,
            decided_at=decided_at,
            session_id=session_id,
            dry_run=dry_run,
        )

    def prove_startup_completion(
        self, agent: UUID, previous: HostTurnResult | None, input_key: str
    ) -> HostTurnResult | None:
        return self._proofs(agent).prove_startup_completion(agent, previous, input_key)

    def prove_reconciliation(
        self,
        agent: UUID,
        session_id: str,
        provider_turn_id: str | None,
        input_key: str,
    ) -> HostTurnResult:
        return self._proofs(agent).prove_reconciliation(
            agent, session_id, provider_turn_id, input_key
        )

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        return self._adapter(agent).schedule_work(agent)

    def interrupt(self, agent: UUID) -> bool:
        return self._adapter(agent).interrupt(agent)

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        return self._adapter(agent).stopped_work(agent)

    def active_handoff(self, agent: UUID) -> tuple[int | None, bool]:
        # An applied pin cannot change while a claim is running or awaiting reconciliation.
        pin = self.store.pin(agent)
        handoff = None if pin is None else pin.quota_transition
        return (None, False) if handoff is None else (handoff.inbox_id, handoff.wake is True)

    def consumed_inputs(
        self, agent: UUID, previous: HostTurnResult | None, keys: tuple[str, ...]
    ) -> frozenset[str] | None:
        return consumed_record_inputs(self.settings.get(agent), previous, keys)

    async def quiesce_frozen(self, agent: UUID) -> None:
        await self._adapter(agent).quiesce_frozen(agent)

    async def quiesce_frozen_residents(self) -> None:
        for adapter in (self.initial, *(rev.adapter for rev in self.revisions.values())):
            await adapter.quiesce_frozen_residents()

    async def monitor(self, stop: asyncio.Event, *, poll_s: float) -> None:
        while not stop.is_set():
            await self.quiesce_frozen_residents()
            if self.quota is not None:
                for agent, (harness, inbox_id) in tuple(self._warning_claims.items()):
                    if self._warning_claims.get(agent) == (harness, inbox_id):
                        _ = await self.quota.warn(agent, harness, inbox_id)
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: Callable[[int, int, str], None] | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome:
        agent = request.agent
        saved = self.store.saved.get(agent)
        profile = self.settings[agent]
        previous_turn = request.previous
        previous = None if previous_turn is None else previous_turn.result
        revision = self.revisions.get(agent)
        if revision is not None:
            _ = await revision.ready.wait()
        adapter = self._adapter(agent)
        if (
            saved is not None
            and (
                saved.switched or (saved.pin is not None and saved.pin.quota_transition is not None)
            )
            and previous is not None
            and previous.harness != profile.harness.value
            and (
                profile.external_handoff is None
                or not profile.external_handoff.matches_result(previous)
            )
        ):
            switch_previous = await asyncio.to_thread(
                self.store.previous_in, agent, profile.harness
            )
            request = replace(
                request,
                previous=None
                if switch_previous is None
                else PreviousTurn(switch_previous, previous_turn.reply if previous_turn else None),
            )
            if profile.external_handoff is not None:
                adapter = self.make_adapter({agent: replace(profile, external_handoff=None)})
        return await self._run_provider(adapter, profile.harness, request, draft, on_work_step)

    async def _run_provider(
        self,
        adapter: HostHarnessAdapter,
        harness: Harness,
        request: HarnessTurn,
        draft: Callable[[int, int, str], None] | None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None,
    ) -> HarnessTurnOutcome:
        quota = self.quota
        receipt = request.inbound.receipt
        if quota is not None:
            warnings = await quota.warn(receipt.agent, harness, receipt.inbox_id)
            request = replace(request, quota_warnings=warnings)
            self._warning_claims[receipt.agent] = (harness, receipt.inbox_id)
        try:
            outcome = await adapter.run_turn(request, draft=draft, on_work_step=on_work_step)
        except HarnessQuotaExhaustedError as error:
            if quota is not None:
                await quota.record_fault(harness, error)
            raise
        finally:
            _ = self._warning_claims.pop(receipt.agent, None)
        if outcome.quota is not None and quota is not None:
            await quota.record_fault(harness, outcome.quota)
            return replace(
                outcome,
                status=HarnessOutcomeStatus.QUOTA_EXHAUSTED,
            )
        return outcome

    async def _prepare_handoff(
        self, agent: UUID, transition: QuotaTransition, letter: str | None
    ) -> InboundRequest:
        return await prepare_handoff(self.projection, agent, transition, letter)

    async def queue_restart(
        self,
        agent: UUID,
        restart: PendingHarnessRestart,
        letter: str,
        authorize: Callable[[], None],
    ) -> None:
        if await asyncio.to_thread(self.store.writes.client_owned, agent):
            raise RuntimeConflictError("The current session is owned by the attached client")
        request = await self._prepare_handoff(agent, restart.transition, letter)
        authorize()
        if self.store.pending(agent) is not None:
            raise RuntimeConflictError("A harness restart is already queued")
        if self.active_harness(agent) != restart.transition.from_harness:
            raise RuntimeConflictError("The caller's harness changed while queuing its restart")
        inbox_id = record_handoff(self.store.writes, request)
        transition = restart.transition.model_copy(update={"inbox_id": inbox_id})
        self.store.queue_restart(agent, restart.model_copy(update={"transition": transition}))

    async def _activate_pin(
        self,
        agent: UUID,
        pin: StoredRuntimePin | None,
        *,
        switched: bool,
        letter: str | None,
    ) -> None:
        pending = self.store.pending(agent)
        transition = None if pin is None else pin.quota_transition
        request = None
        if switched and transition is not None and transition.inbox_id is None:
            request = await self._prepare_handoff(
                agent, transition, transition.letter if letter is None else letter
            )
        await self._retire_for_switch(agent)
        if self.store.pending(agent) != pending:
            raise RuntimeConflictError("A harness restart was queued during writer isolation")
        if switched:
            pin = switch_handoff(self.store.writes, agent, pin, request)
        self.store.save(agent, pin, switched=switched)
        if switched and self.notify_handoff is not None:
            self.notify_handoff(agent)

    async def _swap(
        self, agent: UUID, pin: StoredRuntimePin | None, *, letter: str | None = None
    ) -> HostHarnessConfig:
        old = self.active_harness(agent)
        pin = (
            pin.model_copy(update={"harness": old})
            if pin is not None and pin.harness is None
            else pin
        )
        profile = self.make_settings(self.store.effective(agent, pin))
        new_adapter = self.make_adapter({agent: profile})
        await self._activate_pin(agent, pin, switched=profile.harness != old, letter=letter)
        old_revision = self.revisions.pop(agent, None)
        if old_revision is not None:
            old_revision.stop.set()
        ready, stop = asyncio.Event(), asyncio.Event()

        async def serve() -> None:
            async with new_adapter.resident_scope():
                ready.set()
                _ = await stop.wait()

        self.revisions[agent] = _Revision(new_adapter, stop, ready)
        _ = self.tasks.create_task(serve())
        self.settings[agent] = profile
        return profile

    async def _retire_for_switch(self, agent: UUID) -> None:
        self.store.check_idle(agent)
        if not await self._adapter(agent).isolate_writer(agent):
            raise RuntimeConflictError("The outgoing harness writer is still running")
        self.store.check_idle(agent, check_writer=True)

    async def _configure(
        self,
        agent: UUID,
        request: UserConfigure,
        roster: dict[UUID, Harness],
        workers: dict[UUID, WorkerIdentity],
    ) -> LiveHostModel | None:
        current = roster[agent]
        base = self.store.entries[agent]
        override = request.override
        previous = self.store.pin(agent)
        target = base.harness if override is None else override.harness or current
        if request.message is not None and target == current:
            raise ValueError("A restart letter requires a harness switch")
        pin = user_pin(base, override, previous, current, target, self.clock.now)
        if is_built_in(target):
            if pin is None:
                pin = StoredRuntimePin(harness=target, model=base.model)
            profile = self.store.effective(agent, pin)
            if self.prepare_meiva_harness is None or not await asyncio.to_thread(
                self.prepare_meiva_harness, profile
            ):
                raise ValueError("Meiva Harness requires a configured model")
            return await self._swap_built_in(agent, pin, roster, workers, letter=request.message)
        profile = await self._swap(agent, pin, letter=request.message)
        return self._publish(agent, profile, roster, workers)

    def _publish(
        self,
        agent: UUID,
        profile: HostHarnessConfig,
        roster: dict[UUID, Harness],
        workers: dict[UUID, WorkerIdentity],
    ) -> LiveHostModel | None:
        roster[agent] = profile.harness
        model = _model(profile)
        if model is None:
            _ = self.models.pop(agent, None)
        else:
            self.models[agent] = model
        if (worker := workers.get(agent)) is not None:
            workers[agent] = replace(worker, model=profile.model)
        return model

    async def quota_switch(
        self,
        agent: UUID,
        target: QuotaFallbackEntry,
        transition: QuotaTransition,
        *,
        roster: dict[UUID, Harness],
        workers: dict[UUID, WorkerIdentity],
    ) -> bool:
        previous = self.store.pin(agent)
        pin = StoredRuntimePin(
            harness=target.harness,
            model=target.model,
            reasoning_effort=target.reasoning_effort,
            quota_fallback=None if previous is None else previous.quota_fallback,
            quota_transition=transition,
        )
        try:
            if is_built_in(target.harness):
                _ = await self._swap_built_in(agent, pin, roster, workers)
                return True
            profile = await self._swap(agent, pin)
        except RuntimeConflictError:
            return False
        except (OSError, SQLiteError, ValueError) as error:
            logger.opt(exception=False).debug(
                "Agent {} quota fallback cannot switch: {}", agent, type(error).__name__
            )
            return False
        _ = self._publish(agent, profile, roster, workers)
        return True

    async def _swap_built_in(
        self,
        agent: UUID,
        pin: StoredRuntimePin,
        roster: dict[UUID, Harness],
        workers: dict[UUID, WorkerIdentity],
        *,
        letter: str | None = None,
    ) -> LiveHostModel:
        if pin.model is None:
            raise ValueError("Meiva requires an explicit model")
        await self._activate_pin(agent, pin, switched=not is_built_in(roster[agent]), letter=letter)
        if (revision := self.revisions.pop(agent, None)) is not None:
            revision.stop.set()
        roster[agent] = DEFAULT_HARNESS
        model = self.models[agent] = LiveHostModel(
            model=pin.model, reasoning_effort=pin.reasoning_effort
        )
        if (worker := workers.get(agent)) is not None:
            workers[agent] = replace(worker, model=pin.model)
        return model

    async def close(self) -> None:
        for revision in self.revisions.values():
            revision.stop.set()

    async def route(
        self, raw: bytes, roster: dict[UUID, Harness], workers: dict[UUID, WorkerIdentity]
    ) -> tuple[int, bytes, str]:
        try:
            request = UserConfigure.model_validate_json(raw)
            agent = request.agent
            if agent not in roster:
                return json_response(404, {"error": "Agent is not active on this Host"})
            lock = self.locks.setdefault(agent, asyncio.Lock())
            if self.store.pending(agent) is not None:
                return json_response(409, {"error": "Agent has a running turn or runtime update"})
            self.store.check_idle(agent)
            async with lock:
                if self.store.pending(agent) is not None:
                    return json_response(409, {"error": "Agent has a queued harness switch"})
                self.store.check_idle(agent)
                model = await self._configure(agent, request, roster, workers)
            return json_response(
                200,
                {
                    "agent": str(agent),
                    "harness": roster[agent].value,
                    "host_model": None if model is None else model.model_dump(),
                },
            )
        except RuntimeConflictError as exc:
            return json_response(409, {"error": str(exc)})
        except NotCurrentHostError:
            return json_response(409, {"error": "Agent has no writable local placement"})
        except ValidationError:
            return json_response(400, {"error": "Invalid runtime configuration"})
        except ValueError as exc:
            return json_response(400, {"error": str(exc)})


def _model(profile: HostHarnessConfig) -> LiveHostModel | None:
    if profile.model is None or not profile.model.strip() or len(profile.model) > 256:
        return None
    return LiveHostModel(model=profile.model, reasoning_effort=profile.reasoning_effort)


async def open_runtime_harnesses(
    runtime: RuntimeStore,
    configs: dict[UUID, HostHarnessConfig],
    settings: Callable[[AgentConfig], HostHarnessConfig],
    clock: Clock,
    register_tools: Callable[[HarnessTurn, HostHarnessConfig], HostToolLaunch] | None,
    serving: AsyncExitStack,
) -> RuntimeHarnesses:
    writes, meter = runtime.writes, ContextUsageStore()
    observers: list[CliTurnObserver] = []

    def observe(agent: UUID, after: int, usage: tuple[HostUsageRow, ...]) -> None:
        for observer in observers:
            observer(agent, after, usage)

    def adapter(settings: Mapping[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            settings,
            writes,
            clock=clock,
            register_tools=register_tools,
            observe_cli_turn=observe,
            timestamps=TimestampSource(clock, timestamps_enabled=False),
            context_usage=meter,
        )

    initial = adapter(configs)
    _ = await serving.enter_async_context(initial.resident_scope())
    tasks = await serving.enter_async_context(asyncio.TaskGroup())
    live = RuntimeHarnesses(runtime, initial, configs, settings, adapter, tasks, clock)
    live.cli_turn_observers = observers
    _ = serving.push_async_callback(live.close)
    return live


# meiva:note
# `meiva agents configure` on the host that runs the Agent: `CurrentPlacement` brings the call
# here, and an Agent's number is already its UUID (`with_agent_refs`).
def runtime_route(
    harness: RuntimeHarnesses, roster: dict[UUID, Harness], workers: dict[UUID, WorkerIdentity]
) -> Callable[[bytes], Awaitable[tuple[int, bytes, str]]]:
    return partial(harness.route, roster=roster, workers=workers)
