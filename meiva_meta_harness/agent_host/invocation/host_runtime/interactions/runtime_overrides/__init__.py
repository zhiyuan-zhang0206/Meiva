import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from functools import partial
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from base.agents.messages.timestamp_policy import TimestampSource
from base.api_contracts.agent_contract import DEFAULT_HARNESS, Harness, is_built_in
from base.api_contracts.conversation.live_chat import LiveHostModel
from base.clock import Clock
from base.host.boundary.untyped import object_of
from base.lm.harness.protocol import HarnessSession
from base.log import logger
from meiva_meta_harness.agent_host.invocation.completion import to_its_end
from meiva_meta_harness.agent_host.invocation.composer.input_context import InputContext
from meiva_meta_harness.agent_host.invocation.composer.recall import InputRecall
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    PreviousTurn,
    SenderLookup,
    TurnResultLike,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    WorkerIdentity,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory
from meiva_meta_harness.agent_host.invocation.provider.context_window import ContextUsageStore
from meiva_meta_harness.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.roster_changes import WatchedDict
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
)
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, NotCurrentHostError
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

from ....external.host_projection import ExternalRecordSource
from ....external.host_projection_reads import (
    projection_sources,
    runtime_projection,
)
from ...capabilities.user.contracts import (
    HarnessTransition,
    PendingHarnessRestart,
    StoredRuntimePin,
    UserConfigure,
)
from ...capabilities.user.contracts import user_json as json_response
from ...config import AgentConfig, HostConfig, StrictJSON
from ...provider_settings import CheckModel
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


def _decode(pin: str | None, *, switched: bool) -> _Saved:
    stored = None if pin is None else _STORED_PIN.validate_json(pin)
    if isinstance(stored, _QueuedRuntime):
        return _Saved(stored.pin, switched, stored.restart)
    return _Saved(stored, switched)


def _entry(config: HostConfig, base: AgentConfig, harness: Harness) -> AgentConfig:
    if harness is base.harness:
        return base
    if config.executable_for(harness) is None:
        raise ValueError("Harness switching requires a configured executable for the target")
    return AgentConfig.model_validate(
        {
            **base.model_dump(),
            "harness": harness,
            "meiva_harness": None,
            "reasoning_effort": None,
        }
    )


class RuntimeStore:
    def __init__(
        self,
        writes: HostLocalWrites,
        config: HostConfig,
    ) -> None:
        self.writes = writes
        self.config = config
        node = writes.node
        self.database = node.host_db.with_name("runtime-overrides.sqlite3")
        with node.commit_gate:
            RUNTIME_OVERRIDES_DB.ensure(self.database, darwin=node.darwin, timeout_s=node.timeout_s)
        self.entries = WatchedDict(
            writes.changes.mark, ((entry.agent, entry) for entry in config.agents)
        )
        self.saved: dict[UUID, _Saved] = {}
        self.running: Callable[[UUID], bool] | None = None

    def load(self) -> HostConfig:
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides")
            rows = TypeAdapter(list[tuple[str, str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        for agent, pin, switched in rows:
            self.saved[UUID(agent)] = _decode(pin, switched=bool(switched))
        return self.config.model_copy(
            update={
                "agents": [self.resume_entry(entry) for entry in self.config.agents],
            }
        )

    def row(self, agent: UUID) -> tuple[str | None, bool] | None:
        """This Agent's saved runtime as stored, for the Host it moves to."""
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute(
                "SELECT pin, switched FROM host_runtime_overrides WHERE agent = ?", (str(agent),)
            )
            rows = TypeAdapter(list[tuple[str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        return None if not rows else (rows[0][0], bool(rows[0][1]))

    def adopt(self, agent: UUID, row: tuple[str | None, bool] | None) -> None:
        """Take over the saved runtime an Agent had on the Host it moved from."""
        if row is None:
            return
        pin, switched = row
        saved = _decode(pin, switched=switched)
        with self.writes.node.commit_gate, self._write() as conn:
            _ = conn.execute(
                "INSERT OR REPLACE INTO host_runtime_overrides (agent, pin, switched) "
                "VALUES (?, ?, ?)",
                (str(agent), pin, int(switched)),
            )
        self.saved[agent] = saved

    def forget(self, agent: UUID) -> None:
        with self.writes.node.commit_gate, self._write() as conn:
            _ = conn.execute("DELETE FROM host_runtime_overrides WHERE agent = ?", (str(agent),))
        _ = self.saved.pop(agent, None)
        _ = self.entries.pop(agent, None)

    def switched_agents(self) -> frozenset[UUID]:
        return frozenset(agent for agent, saved in self.saved.items() if saved.switched)

    def resume_entry(self, entry: AgentConfig) -> AgentConfig:
        """The entry on the harness its next session opens on, which its last turn may not be."""
        saved = self.saved.get(entry.agent)
        if saved is None or not saved.switched or saved.pin is None or saved.pin.harness is None:
            return entry
        if self.config.executable_for(saved.pin.harness) is None:
            # `effective` refuses this Agent alone when its runtime is prepared.
            return entry
        return _entry(self.config, entry, saved.pin.harness)

    def previous_in(self, agent: UUID, harness: Harness) -> TurnResultLike | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            previous = latest_projected_turn(conn, harness=harness.value)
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
                }
            )
        entry = _entry(self.config, base, harness)
        return AgentConfig.model_validate({**entry.model_dump(), **updates})

    def _write(self) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return RUNTIME_OVERRIDES_DB.write(
            self.database, darwin=node.darwin, timeout_s=node.timeout_s
        )

    def check_idle(self, agent: UUID) -> None:
        if self.running is not None and self.running(agent):
            raise RuntimeConflictError("Agent has a running or unresolved turn")
        with self.writes.local_turn_transaction(agent, write=False) as (_conn, hosted):
            if hosted.runner is not Runner.HOST:
                raise RuntimeConflictError("The current session is owned by the attached client")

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
        self.writes.require_not_moving(agent)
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


class RuntimeHarnesses:
    def __init__(
        self,
        store: RuntimeStore,
        initial: HostHarnessAdapter,
        settings: dict[UUID, HostHarnessConfig],
        make_settings: Callable[[AgentConfig], HostHarnessConfig],
        make_adapter: Callable[[Mapping[UUID, HostHarnessConfig]], HostHarnessAdapter],
        clock: Clock,
    ) -> None:
        self.store, self.initial, self.settings = store, initial, settings
        self.make_settings, self.make_adapter = make_settings, make_adapter
        self.prepare_meiva_harness: Callable[[AgentConfig], bool] | None = None
        self.clock = clock
        self.projection = runtime_projection(
            store.writes,
            self._projection_source,
            clock.now,
        )
        self.notify_handoff: Callable[[UUID], None] | None = None
        self.sender_lookup: SenderLookup | None = None
        self.standing_context: Callable[[UUID], HostedMemory] | None = None
        self.admit_restart: Callable[[UUID], Awaitable[bool]] | None = None
        self.check_model: CheckModel | None = None
        self.revisions: dict[UUID, HostHarnessAdapter] = {}
        self.sessions: dict[HarnessSession, HostHarnessAdapter] = {}
        self.retire_session: Callable[[UUID], Awaitable[None]] | None = None
        self.locks: dict[UUID, asyncio.Lock] = {}
        # A queued restart and a switch each check the saved runtime, then replace it.
        self._saving = asyncio.Lock()
        self.models = WatchedDict(
            store.writes.changes.mark,
            {
                agent: model
                for agent, profile in settings.items()
                if (model := _model(profile)) is not None
            }.items(),
        )
        for agent in settings:
            pin = self.store.pin(agent)
            if pin is not None and is_built_in(pin.harness) and pin.model is not None:
                self.models[agent] = LiveHostModel(
                    model=pin.model, reasoning_effort=pin.reasoning_effort
                )

    def prepare_birth(self, entry: AgentConfig) -> HostHarnessConfig | None:
        """Build a born Agent's launch settings before it activates: an external CLI profile,
        or None once the built-in Meiva Harness launch configuration is prepared."""
        if not is_built_in(entry.harness):
            return self.make_settings(entry)
        if self.prepare_meiva_harness is None or not self.prepare_meiva_harness(entry):
            raise ValueError("Meiva Harness is not configured on this host")
        return None

    def register_birth(self, entry: AgentConfig, settings: HostHarnessConfig | None) -> None:
        agent = entry.agent
        self.store.entries[agent] = entry
        if settings is not None:
            self.initial.register_birth(agent, settings)
            self.settings[agent] = settings
        if (model := _model(entry)) is not None:
            self.models[agent] = model
        pin = self.store.pin(agent)
        if pin is not None and is_built_in(pin.harness) and pin.model is not None:
            self.models[agent] = LiveHostModel(
                model=pin.model, reasoning_effort=pin.reasoning_effort
            )

    def forget(self, agent: UUID) -> None:
        """Drop an Agent that now lives on another Host."""
        self.initial.forget(agent)
        _ = self.revisions.pop(agent, None)
        _ = self.settings.pop(agent, None)
        _ = self.models.pop(agent, None)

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
        return self.initial if revision is None else revision

    def record_profile(self, agent: UUID, harness: str) -> HostHarnessConfig | None:
        profile = self.settings.get(agent)
        if profile is not None and profile.record_provider_home(harness) is not None:
            return profile
        if self.store.saved.get(agent) is None:
            return profile
        base = self.store.entries[agent]
        return self.make_settings(_entry(self.store.config, base, Harness(harness)))

    def _projection_source(self, agent: UUID, harness: str) -> ExternalRecordSource | None:
        profile = self.record_profile(agent, harness)
        return None if profile is None else projection_sources(profile).get(harness)

    def active_handoff(self, agent: UUID) -> tuple[int | None, bool]:
        # An applied pin cannot change while a claim is running or awaiting reconciliation.
        pin = self.store.pin(agent)
        handoff = None if pin is None else pin.transition
        return (None, False) if handoff is None else (handoff.inbox_id, handoff.wake is True)

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        adapter = self._adapter(agent)
        saved = self.store.saved.get(agent)
        profile = self.settings[agent]
        previous = None if first is None else first.previous
        if (
            first is not None
            and saved is not None
            and (saved.switched or (saved.pin is not None and saved.pin.transition is not None))
            and previous is not None
            and previous.result.harness != profile.harness.value
        ):
            switch_previous = await asyncio.to_thread(
                self.store.previous_in, agent, profile.harness
            )
            first = replace(
                first,
                previous=None
                if switch_previous is None
                else PreviousTurn(switch_previous, previous.reply),
            )
        session = await adapter.open_session(agent, first)
        self.sessions[session] = adapter
        return session

    async def _prepare_handoff(
        self, agent: UUID, transition: HarnessTransition, letter: str | None
    ) -> InboundRequest:
        return await prepare_handoff(self.projection, agent, transition, letter)

    async def queue_restart(
        self,
        agent: UUID,
        restart: PendingHarnessRestart,
        letter: str,
    ) -> None:
        if await asyncio.to_thread(self.store.writes.client_owned, agent):
            raise RuntimeConflictError("The current session is owned by the attached client")
        request = await self._prepare_handoff(agent, restart.transition, letter)
        async with self._saving:
            if self.store.pending(agent) is not None:
                raise RuntimeConflictError("A harness restart is already queued")
            if self.active_harness(agent) != restart.transition.from_harness:
                raise RuntimeConflictError("The caller's harness changed while queuing its restart")
            inbox_id = await asyncio.to_thread(record_handoff, self.store.writes, request)
            transition = restart.transition.model_copy(update={"inbox_id": inbox_id})
            queued = restart.model_copy(update={"transition": transition})
            await asyncio.to_thread(self.store.queue_restart, agent, queued)

    async def _activate_pin(
        self,
        agent: UUID,
        pin: StoredRuntimePin | None,
        *,
        switched: bool,
        letter: str | None,
    ) -> None:
        pending = self.store.pending(agent)
        transition = None if pin is None else pin.transition
        request = None
        if switched and transition is not None and transition.inbox_id is None:
            request = await self._prepare_handoff(agent, transition, letter)
        await self._retire_for_switch(agent)
        async with self._saving:
            if self.store.pending(agent) != pending:
                raise RuntimeConflictError("A harness restart was queued during writer isolation")
            if switched:
                pin = await asyncio.to_thread(
                    switch_handoff, self.store.writes, agent, pin, request
                )
            await asyncio.to_thread(self.store.save, agent, pin, switched=switched)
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
        self.revisions[agent] = new_adapter
        self.settings[agent] = profile
        return profile

    async def _retire_for_switch(self, agent: UUID) -> None:
        await asyncio.to_thread(self.store.check_idle, agent)
        if self.retire_session is not None:
            await self.retire_session(agent)
        await asyncio.to_thread(self.store.check_idle, agent)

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

    async def apply_restart(
        self,
        agent: UUID,
        restart: PendingHarnessRestart,
        *,
        roster: dict[UUID, Harness],
        workers: dict[UUID, WorkerIdentity],
    ) -> bool:
        target = restart.target
        pin = StoredRuntimePin(
            harness=target.harness,
            model=target.model,
            reasoning_effort=target.reasoning_effort,
            transition=restart.transition,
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
                "Agent {} could not apply the requested harness restart: {}",
                agent,
                type(error).__name__,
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
        _ = self.revisions.pop(agent, None)
        roster[agent] = DEFAULT_HARNESS
        model = self.models[agent] = LiveHostModel(
            model=pin.model, reasoning_effort=pin.reasoning_effort
        )
        if (worker := workers.get(agent)) is not None:
            workers[agent] = replace(worker, model=pin.model)
        return model

    async def _checked(
        self, agent: UUID, request: UserConfigure, current: Harness
    ) -> UserConfigure:
        """The request with its model as this host's catalogue names it, or a refusal."""
        pin = request.override
        if pin is None or self.check_model is None:
            return request
        try:
            model, effort = await self.check_model(
                pin.harness or current, pin.model, pin.reasoning_effort
            )
        except ValueError as exc:
            running = self.models.get(agent)
            if running is None or running.model != pin.model or pin.harness not in {None, current}:
                raise
            raise ValueError(
                f"{exc} The Agent already runs on {pin.model} and can keep it, but any change to "
                "its settings, reasoning effort included, is checked against this list."
            ) from exc
        checked = pin.model_copy(update={"model": model, "reasoning_effort": effort})
        return request.model_copy(update={"override": checked})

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
            await asyncio.to_thread(self.store.check_idle, agent)
            request = await self._checked(agent, request, roster[agent])
            async with lock:
                if self.store.pending(agent) is not None:
                    return json_response(409, {"error": "Agent has a queued harness switch"})
                await asyncio.to_thread(self.store.check_idle, agent)
                model = await to_its_end(self._configure(agent, request, roster, workers))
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


def _model(profile: HostHarnessConfig | AgentConfig) -> LiveHostModel | None:
    if profile.model is None or not profile.model.strip() or len(profile.model) > 256:
        return None
    return LiveHostModel(model=profile.model, reasoning_effort=profile.reasoning_effort)


def open_runtime_harnesses(
    runtime: RuntimeStore,
    configs: dict[UUID, HostHarnessConfig],
    settings: Callable[[AgentConfig], HostHarnessConfig],
    clock: Clock,
    register_tools: Callable[[UUID, HostHarnessConfig], HostToolLaunch] | None,
    rng: random.Random,
) -> RuntimeHarnesses:
    writes = runtime.writes
    meter = ContextUsageStore(writes.changes.mark)
    timestamps = TimestampSource(clock, timestamps_enabled=False)
    context = InputContext(writes, clock, InputRecall(writes, rng), timestamps=timestamps)

    def adapter(settings: Mapping[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            settings,
            writes,
            clock=clock,
            register_tools=register_tools,
            timestamps=timestamps,
            context_usage=meter,
            input_context=context,
        )

    return RuntimeHarnesses(runtime, adapter(configs), configs, settings, adapter, clock)


# meiva:note
# `meiva agents configure` on the host that runs the Agent: the user relay brings the call
# here, and an Agent's number is already its UUID (`with_agent_refs`).
def runtime_route(
    harness: RuntimeHarnesses, roster: dict[UUID, Harness], workers: dict[UUID, WorkerIdentity]
) -> Callable[[bytes], Awaitable[tuple[int, bytes, str]]]:
    return partial(harness.route, roster=roster, workers=workers)
