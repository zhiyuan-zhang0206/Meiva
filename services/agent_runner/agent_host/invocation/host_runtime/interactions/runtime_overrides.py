import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, AsyncExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from sqlite3 import Connection
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
from base.agents.runtime_events.host_provider_writer import provider_writer_pending
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from base.host.private_storage import open_private_file
from base.lm.harness.session import BackgroundItem
from services.agent_runner.agent_host.invocation.external.host_agy_background import (
    HostAgyBackground,
)
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_record import consumed_record_inputs
from services.agent_runner.agent_host.invocation.external.host_residents import CliTurnObserver
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_completed,
    latest_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch

from ..config import AgentConfig, NodeConfig, StrictJSON
from ..peer.operator_activity import WorkerIdentity
from ..peer.operator_wire import LiveHostModel
from .operator_contracts import operator_json as json_response

RUNTIME_PATH = "/host-local/agents/runtime"


class RuntimePin(StrictJSON):
    harness: Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY] | None = None
    model: Annotated[str, Field(pattern=r"\S", max_length=256)]
    reasoning_effort: str | None = None


class RuntimeCommand(StrictJSON):
    agent: UUID | Annotated[int, Field(gt=0)]
    override: RuntimePin | None


@dataclass(frozen=True, slots=True)
class _Saved:
    pin: RuntimePin | None
    switched: bool


class RuntimeConflictError(ValueError): ...


def _entry(config: NodeConfig, base: AgentConfig, harness: Harness) -> AgentConfig:
    if harness is base.harness:
        return base
    if config.executable_for(harness) is None:
        raise ValueError("Harness switching requires a configured executable for the target")
    return AgentConfig.model_validate(
        {
            **base.model_dump(),
            "harness": harness,
            "antigravity_workspace_reads": {},
            "codex_workspace_tools": False,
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
    def __init__(self, writes: HostLocalWrites, config: NodeConfig) -> None:
        self.writes = writes
        self.config = config
        self.database = writes.node.node_database.with_name("runtime-overrides.sqlite3")
        self.entries = {entry.agent: entry for entry in config.agents}
        self.saved: dict[UUID, _Saved] = {}

    def load(self) -> NodeConfig:
        node = self.writes.node
        os.close(open_private_file(str(self.database), os.O_RDWR | os.O_CREAT))
        with node.commit_gate, self._write() as conn:
            _ensure_overrides_schema(conn)
            cursor = conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides")
            rows = TypeAdapter(list[tuple[str, str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        for agent, pin, switched in rows:
            self.saved[UUID(agent)] = _Saved(
                None if pin is None else RuntimePin.model_validate_json(pin), bool(switched)
            )
        return self.config.model_copy(
            update={
                "agents": [self._resume_entry(entry) for entry in self.config.agents],
            }
        )

    def _resume_entry(self, entry: AgentConfig) -> AgentConfig:
        saved = self.saved.get(entry.agent)
        if saved is None or not saved.switched or not entry.activate or entry.directory_only:
            return entry
        node = self.writes.node
        database = node.agent_state_dir / str(entry.agent) / "agent.db"
        if database.resolve() != database:
            raise ValueError("Agent runtime database must belong to the locked Host home")
        if not database.is_file():
            return entry
        with node.commit_gate:
            self.writes.ensure_agent_migrated(database)
            with read_transaction(database, timeout_s=node.timeout_s) as conn:
                previous = latest_completed(conn) if has_turn_schema(conn) else None
        if previous is None or previous.result is None:
            return entry
        handoff = entry.external_handoff
        if handoff is not None and handoff.matches_result(previous.result):
            return entry
        return _entry(self.config, entry, Harness(previous.result.harness))

    def effective(self, agent: UUID, pin: RuntimePin | None) -> AgentConfig:
        base = self.entries[agent]
        if pin is None:
            return base
        entry = _entry(self.config, base, pin.harness or base.harness)
        return AgentConfig.model_validate(
            {
                **entry.model_dump(),
                "model": pin.model,
                "reasoning_effort": pin.reasoning_effort,
            }
        )

    def _write(self) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return write_transaction(self.database, darwin=node.darwin, timeout_s=node.timeout_s)

    def check_idle(self, agent: UUID, *, check_writer: bool = False) -> None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Agent has no writable local placement")
            latest = latest_turn(conn) if has_turn_schema(conn) else None
            if latest is not None and latest.status in (
                HostTurnStatus.RUNNING,
                HostTurnStatus.RECONCILIATION_REQUIRED,
            ):
                raise RuntimeConflictError("Agent has a running or unresolved turn")
            if check_writer and provider_writer_pending(conn):
                raise RuntimeConflictError("Agent still has a retained provider writer")

    def save(self, agent: UUID, pin: RuntimePin | None, *, switched: bool) -> None:
        previous = self.saved.get(agent)
        switched = switched or (previous is not None and previous.switched)
        with self.writes.node.commit_gate, self._write() as conn:
            _ensure_overrides_schema(conn)
            if pin is None and not switched:
                _ = conn.execute(
                    "DELETE FROM host_runtime_overrides WHERE agent = ?", (str(agent),)
                )
            else:
                _ = conn.execute(
                    """
                    INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, ?, ?)
                    ON CONFLICT(agent) DO UPDATE SET pin = excluded.pin, switched = excluded.switched
                """,
                    (str(agent), None if pin is None else pin.model_dump_json(), int(switched)),
                )
        self.saved[agent] = _Saved(pin, switched)


@dataclass(slots=True)
class _Revision:
    adapter: HostHarnessAdapter
    stop: asyncio.Event
    ready: asyncio.Event


class RuntimeHarnesses:
    def __init__(
        self,
        store: RuntimeStore,
        initial: HostHarnessAdapter,
        settings: dict[UUID, HostHarnessConfig],
        make_settings: Callable[[AgentConfig], HostHarnessConfig],
        make_adapter: Callable[
            [Mapping[UUID, HostHarnessConfig], HostAgyBackground | None], HostHarnessAdapter
        ],
        background: HostAgyBackground,
        tasks: asyncio.TaskGroup,
    ) -> None:
        self.store, self.initial, self.settings = store, initial, settings
        self.make_settings, self.make_adapter = make_settings, make_adapter
        self.background, self.tasks = background, tasks
        self.revisions: dict[UUID, _Revision] = {}
        # Told of each turn a CLI ran by itself once it is on the timeline (`HostResidents`).
        self.cli_turn_observers: list[CliTurnObserver] = []
        self.locks: dict[UUID, asyncio.Lock] = {}
        self.models = {
            agent: model
            for agent, profile in settings.items()
            if (model := _model(profile)) is not None
        }

    def register_birth(self, entry: AgentConfig, settings: HostHarnessConfig) -> None:
        agent = entry.agent
        self.initial.register_birth(agent, settings)
        self.store.entries[agent] = entry
        self.settings[agent] = settings
        if (model := _model(settings)) is not None:
            self.models[agent] = model

    def _adapter(self, agent: UUID) -> HostHarnessAdapter:
        revision = self.revisions.get(agent)
        return self.initial if revision is None else revision.adapter

    def _reader(self, agent: UUID, result: HostTurnResult) -> HostHarnessAdapter:
        profile = self.settings.get(agent)
        saved = self.store.saved.get(agent)
        if (
            profile is None
            or profile.record_provider_home(result.harness) is not None
            or saved is None
            or not saved.switched
        ):
            return self._adapter(agent)
        base = self.store.entries[agent]
        original = self.make_settings(base)
        if original.record_provider_home(result.harness) is None:
            original = self.make_settings(_entry(self.store.config, base, Harness(result.harness)))
        return self.make_adapter({agent: original}, None)

    async def read_reply(self, agent: UUID, result: HostTurnResult) -> str:
        return await self._reader(agent, result).read_reply(agent, result)

    def read_work_steps(
        self, agent: UUID, result: HostTurnResult, key: str
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        return self._reader(agent, result).read_work_steps(agent, result, key)

    def read_input_timestamp(self, agent: UUID, result: HostTurnResult, key: str) -> str | None:
        return self._reader(agent, result).read_input_timestamp(agent, result, key)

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
        generation: int,
        operator: str,
        decided_at: datetime,
        session_id: str | None = None,
        dry_run: bool = False,
    ) -> tuple[HostTurnRecord, str]:
        return await self._adapter(agent).reconcile_agy_turn(
            agent,
            inbox_id,
            generation=generation,
            operator=operator,
            decided_at=decided_at,
            session_id=session_id,
            dry_run=dry_run,
        )

    def prove_startup_completion(
        self, agent: UUID, previous: HostTurnResult | None, input_key: str
    ) -> HostTurnResult | None:
        return self._adapter(agent).prove_startup_completion(agent, previous, input_key)

    def prove_reconciliation(
        self,
        agent: UUID,
        session_id: str,
        provider_turn_id: str | None,
        input_key: str,
    ) -> HostTurnResult:
        return self._adapter(agent).prove_reconciliation(
            agent, session_id, provider_turn_id, input_key
        )

    def schedule_work(self, agent: UUID, generation: int) -> tuple[BackgroundItem, ...]:
        return self._adapter(agent).schedule_work(agent, generation)

    def interrupt(self, agent: UUID) -> bool:
        return self._adapter(agent).interrupt(agent)

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        return self._adapter(agent).stopped_work(agent)

    def consumed_inputs(
        self, agent: UUID, previous: HostTurnResult | None, keys: tuple[str, ...]
    ) -> frozenset[str] | None:
        return consumed_record_inputs(self.settings.get(agent), previous, keys)

    async def quiesce_frozen_residents(self) -> None:
        for adapter in (self.initial, *(rev.adapter for rev in self.revisions.values())):
            await adapter.quiesce_frozen_residents()

    async def monitor(self, stop: asyncio.Event, *, poll_s: float) -> None:
        while not stop.is_set():
            await self.quiesce_frozen_residents()
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)

    async def run_turn(
        self,
        request: HostTurnInput,
        *,
        draft: Callable[[int, int, str], None] | None = None,
        on_work_step: Callable[[], None] | None = None,
    ) -> HostTurnResult:
        agent = request.inbound.receipt.agent
        saved = self.store.saved.get(agent)
        profile = self.settings[agent]
        previous = request.previous
        revision = self.revisions.get(agent)
        if revision is not None:
            _ = await revision.ready.wait()
        if (
            saved is not None
            and saved.switched
            and previous is not None
            and previous.harness != profile.harness.value
            and (
                profile.external_handoff is None
                or not profile.external_handoff.matches_result(previous)
            )
        ):
            request = replace(request, previous=None)
            if profile.external_handoff is not None:
                adapter = self.make_adapter({agent: replace(profile, external_handoff=None)}, None)
                return await adapter.run_turn(request, draft=draft, on_work_step=on_work_step)
        return await self._adapter(agent).run_turn(request, draft=draft, on_work_step=on_work_step)

    async def run_inbox(
        self, turns: HostTurnExecutor, agent: UUID, wake: asyncio.Event, stop: asyncio.Event
    ) -> None:
        lock = self.locks.setdefault(agent, asyncio.Lock())
        while not stop.is_set():
            _ = await wake.wait()
            wake.clear()
            with suppress(AgentFrozenError, NotCurrentHostError):
                while not stop.is_set():
                    async with lock:
                        await self._adapter(agent).quiesce_frozen(agent)
                        if await turns.run_next(agent, wake=wake) is None:
                            break

    async def _swap(self, agent: UUID, pin: RuntimePin | None) -> HostHarnessConfig:
        old = self.settings[agent]
        pin = (
            pin.model_copy(update={"harness": old.harness})
            if pin is not None and pin.harness is None
            else pin
        )
        profile = self.make_settings(self.store.effective(agent, pin))
        self.store.check_idle(agent)
        new_adapter = self.make_adapter({agent: profile}, self.background)
        await self._adapter(agent).retire(agent)
        self.store.check_idle(agent, check_writer=True)
        self.store.save(agent, pin, switched=profile.harness != old.harness)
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
        if profile.harness is Harness.ANTIGRAVITY:
            self.background.homes[agent] = profile.provider_home
        self.settings[agent] = profile
        return profile

    async def close(self) -> None:
        for revision in self.revisions.values():
            revision.stop.set()

    async def route(
        self,
        raw: bytes,
        roster: dict[UUID, Harness],
        workers: dict[UUID, WorkerIdentity],
        resolve: Callable[[int], UUID | None],
    ) -> tuple[int, bytes, str]:
        try:
            request = RuntimeCommand.model_validate_json(raw)
            agent = request.agent
            if isinstance(agent, int):
                agent = await asyncio.to_thread(resolve, agent)
            if agent is None or agent not in roster:
                return json_response(404, {"error": "Agent is not active on this Host"})
            if agent not in self.settings:
                return json_response(
                    400, {"error": "Runtime overrides require an external harness"}
                )
            lock = self.locks.setdefault(agent, asyncio.Lock())
            if lock.locked():
                return json_response(409, {"error": "Agent has a running turn or runtime update"})
            async with lock:
                profile = await self._swap(agent, request.override)
                roster[agent] = profile.harness
                model = _model(profile)
                if model is None:
                    _ = self.models.pop(agent, None)
                else:
                    self.models[agent] = model
                if (worker := workers.get(agent)) is not None:
                    workers[agent] = replace(worker, model=profile.model)
            return json_response(
                200,
                {
                    "agent": str(agent),
                    "harness": profile.harness.value,
                    "host_model": None if model is None else model.model_dump(),
                },
            )
        except RuntimeConflictError as exc:
            return json_response(409, {"error": str(exc)})
        except (AgentFrozenError, NotCurrentHostError):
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
    register_tools: Callable[[HostTurnInput, HostHarnessConfig], HostToolLaunch] | None,
    serving: AsyncExitStack,
) -> RuntimeHarnesses:
    homes = {
        agent: entry.provider_home
        for agent, entry in configs.items()
        if entry.harness is Harness.ANTIGRAVITY
    }
    writes = runtime.writes
    background = HostAgyBackground(writes, clock.now, homes)
    observers: list[CliTurnObserver] = []

    def observe(agent: UUID, generation: int, result: HostTurnResult, after: int) -> None:
        for observer in observers:
            observer(agent, generation, result, after)

    def adapter(
        settings: Mapping[UUID, HostHarnessConfig], agy: HostAgyBackground | None
    ) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            settings,
            writes,
            clock=clock,
            background=agy,
            register_tools=register_tools,
            observe_cli_turn=observe,
        )

    initial = adapter(configs, background)
    _ = await serving.enter_async_context(initial.resident_scope())
    tasks = await serving.enter_async_context(asyncio.TaskGroup())
    live = RuntimeHarnesses(runtime, initial, configs, settings, adapter, background, tasks)
    live.cli_turn_observers = observers
    _ = serving.push_async_callback(live.close)
    return live


class _AliasLookup(Protocol):
    @property
    def by_alias(self) -> Mapping[int, UUID]: ...


class _NumberLookup(Protocol):
    def lookup(self, alias: int) -> UUID | None: ...


def runtime_route(
    harness: RuntimeHarnesses,
    roster: dict[UUID, Harness],
    workers: dict[UUID, WorkerIdentity],
    aliases: _AliasLookup | None,
    births: _NumberLookup | None,
) -> Callable[[bytes], Awaitable[tuple[int, bytes, str]]]:
    def resolve(number: int) -> UUID | None:
        found = None if aliases is None else aliases.by_alias.get(number)
        return births.lookup(number) if found is None and births is not None else found

    async def handle(raw: bytes) -> tuple[int, bytes, str]:
        return await harness.route(raw, roster, workers, resolve)

    return handle
