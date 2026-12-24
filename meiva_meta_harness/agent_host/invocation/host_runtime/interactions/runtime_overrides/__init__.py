import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, replace
from functools import partial
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from base.agents.messages.timestamp_policy import TimestampSource
from base.api_contracts.agent_contract import DEFAULT_HARNESS, Harness, is_built_in
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.live_chat import LiveHostModel
from base.api_contracts.host.agent_roster import RosterPendingRuntime
from base.clock import Clock
from base.host.boundary.untyped import object_of
from base.lm.harness.protocol import HarnessSession
from base.log import logger
from meiva.support.host_sdk import RestartSelf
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
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory
from meiva_meta_harness.agent_host.invocation.provider.context_window import ContextUsageStore
from meiva_meta_harness.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.roster_changes import WatchedDict
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD
from meiva_meta_harness.storage.schemas.runtime_changes import RUNTIME_CHANGES_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

from ....external.host_projection import ExternalRecordSource
from ....external.host_projection_reads import (
    projection_sources,
    runtime_projection,
)
from ...birth import fresh_agent
from ...capabilities.user.contracts import (
    HarnessTransition,
    PendingRuntime,
    RuntimePin,
    StoredRuntimePin,
    UserConfigure,
)
from ...capabilities.user.contracts import user_json as json_response
from ...config import AgentConfig, NodeConfig, StrictJSON
from ...provider_settings import CatalogueUnreadError, CheckModel
from .handoff import compose_handoff as compose_handoff
from .handoff import pin_for, switch_handoff
from .handoff import prepare_handoff as prepare_handoff
from .handoff import record_handoff as record_handoff


@dataclass(frozen=True, slots=True)
class _Saved:
    pin: StoredRuntimePin | None
    switched: bool
    change: PendingRuntime | None = None
    # The Agent was configured after `change` was saved, by a Host that does not read changes.
    superseded: bool = False


@dataclass(frozen=True, slots=True)
class _Basis:
    """What a request was read on top of. Every change of it makes another one."""

    harness: Harness
    saved: _Saved | None


# A self-restart that waited when its Host was still on a release that kept it next to the pin.
class _QueuedRestart(StrictJSON):
    target: RuntimePin
    transition: HarnessTransition


class _QueuedRuntime(StrictJSON):
    pin: StoredRuntimePin | None
    restart: _QueuedRestart

    def change(self) -> PendingRuntime:
        transition = self.restart.transition
        return PendingRuntime(
            revision=transition.decided_at.isoformat(),
            target=self.restart.target,
            transition=transition,
        )


_STORED_PIN: TypeAdapter[StoredRuntimePin | _QueuedRuntime] = TypeAdapter(
    StoredRuntimePin | _QueuedRuntime
)


class RuntimeConflictError(ValueError): ...


def _stored(pin: StoredRuntimePin | None) -> str | None:
    return None if pin is None else pin.model_dump_json()


def _entry(config: NodeConfig, base: AgentConfig, harness: Harness) -> AgentConfig:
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
        config: NodeConfig,
        entries: Mapping[UUID, AgentConfig],
    ) -> None:
        """`entries` are the registry's, as they are at each reading."""
        self.writes = writes
        self.config = config
        self.entries = entries
        node = writes.node
        self.database = node.host_db.with_name("runtime-overrides.sqlite3")
        self.changes = node.host_db.with_name("runtime-changes.sqlite3")
        with node.commit_gate:
            RUNTIME_OVERRIDES_DB.ensure(self.database, darwin=node.darwin, timeout_s=node.timeout_s)
            RUNTIME_CHANGES_DB.ensure(self.changes, darwin=node.darwin, timeout_s=node.timeout_s)
        self.saved: dict[UUID, _Saved] = {}
        self.running: Callable[[UUID], bool] | None = None

    def load(self) -> None:
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides")
            rows = TypeAdapter(list[tuple[str, str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        with (
            node.commit_gate,
            RUNTIME_CHANGES_DB.read(self.changes, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute("SELECT agent, change, replaces FROM host_runtime_changes")
            changes = TypeAdapter(list[tuple[str, str, str | None]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        for agent, pin, switched in rows:
            stored = None if pin is None else _STORED_PIN.validate_json(pin)
            if isinstance(stored, _QueuedRuntime):
                change = stored.change()
                self._write_change(UUID(agent), change, replaces=stored.pin)
                self._write_pin(UUID(agent), stored.pin, switched=bool(switched))
                self.saved[UUID(agent)] = _Saved(stored.pin, bool(switched), change)
            else:
                self.saved[UUID(agent)] = _Saved(stored, bool(switched))
        for agent, text, replaces in changes:
            self._take_up(UUID(agent), text, replaces)

    # meiva:note
    # A change was asked for on top of certain settings. They are others when the change was applied
    # and the Host ended before it was deleted, or when the Host was on an older release meanwhile and
    # the Agent was configured there. That was the later word, so `admit` gives this one up.
    def _take_up(self, agent: UUID, text: str, replaces: str | None) -> None:
        saved = self.saved.get(agent, _Saved(None, switched=False))
        if saved.change is not None:
            return
        try:
            change = PendingRuntime.model_validate_json(text)
            pin = None if replaces is None else StoredRuntimePin.model_validate_json(replaces)
        except ValidationError:
            # A later release wrote it. The Host and the Agent do without it.
            logger.error("The waiting change of Agent {} cannot be read by this release", agent)
            return
        self.saved[agent] = replace(saved, change=change, superseded=saved.pin != pin)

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

    def adopt(
        self, agent: UUID, row: tuple[str | None, bool] | None, change: PendingRuntime | None
    ) -> None:
        """Take over the saved runtime an Agent had on the Host it moved from."""
        text, switched = row or (None, False)
        pin = None if text is None else StoredRuntimePin.model_validate_json(text)
        self._write_change(agent, change, replaces=pin)
        self._write_pin(agent, pin, switched=switched)
        self.saved[agent] = _Saved(pin, switched, change)

    def forget(self, agent: UUID) -> None:
        self._write_change(agent, None)
        self._write_pin(agent, None, switched=False)
        _ = self.saved.pop(agent, None)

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

    def busy(self, agent: UUID) -> bool:
        return self.running is not None and self.running(agent)

    def require_hosted(self, agent: UUID) -> None:
        with self.writes.local_turn_transaction(agent, write=False) as (_conn, hosted):
            if hosted.runner is not Runner.HOST:
                raise RuntimeConflictError("The current session is owned by the attached client")

    def check_idle(self, agent: UUID) -> None:
        if self.busy(agent):
            raise RuntimeConflictError("Agent has a running or unresolved turn")
        self.require_hosted(agent)

    def pin(self, agent: UUID) -> StoredRuntimePin | None:
        saved = self.saved.get(agent)
        return None if saved is None else saved.pin

    def pending(self, agent: UUID) -> PendingRuntime | None:
        saved = self.saved.get(agent)
        return None if saved is None else saved.change

    def superseded(self, agent: UUID) -> bool:
        saved = self.saved.get(agent)
        return saved is not None and saved.superseded

    def require_latest(self, agent: UUID) -> None:
        if self.superseded(agent):
            raise ValueError("You were configured again after they were saved.")

    def queue(self, agent: UUID, change: PendingRuntime) -> None:
        """Keep a change until the turn ends, in place of one that waits already."""
        self.writes.require_not_moving(agent)
        saved = self.saved.get(agent, _Saved(None, switched=False))
        self._write_change(agent, change, replaces=saved.pin)
        self.saved[agent] = replace(saved, change=change, superseded=False)

    def drop(self, agent: UUID) -> None:
        """Let go of the change that waits."""
        self._write_change(agent, None)
        self.saved[agent] = replace(self.saved[agent], change=None, superseded=False)

    def save(self, agent: UUID, pin: StoredRuntimePin | None, *, switched: bool) -> None:
        """Set what an Agent runs on. No change waits after that."""
        self.writes.require_not_moving(agent)
        previous = self.saved.get(agent)
        switched = switched or (previous is not None and previous.switched)
        # The pin first: a change that is left over after a crash does not fit it any more.
        self._write_pin(agent, pin, switched=switched)
        if previous is not None and previous.change is not None:
            self._write_change(agent, None)
        self.saved[agent] = _Saved(pin, switched)

    def _write_change(
        self,
        agent: UUID,
        change: PendingRuntime | None,
        *,
        replaces: StoredRuntimePin | None = None,
    ) -> None:
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_CHANGES_DB.write(
                self.changes, darwin=node.darwin, timeout_s=node.timeout_s
            ) as conn,
        ):
            if change is None:
                _ = conn.execute("DELETE FROM host_runtime_changes WHERE agent = ?", (str(agent),))
            else:
                _ = conn.execute(
                    "INSERT OR REPLACE INTO host_runtime_changes (agent, change, replaces) "
                    "VALUES (?, ?, ?)",
                    (str(agent), change.model_dump_json(), _stored(replaces)),
                )

    def _write_pin(self, agent: UUID, pin: StoredRuntimePin | None, *, switched: bool) -> None:
        with self.writes.node.commit_gate, self._write() as conn:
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
                    (str(agent), _stored(pin), int(switched)),
                )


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
        # Builds the launch configuration of the built-in harness; calling the result installs it.
        self.prepare_meiva_harness: Callable[[AgentConfig], Callable[[], None] | None] | None = None
        self.clock = clock
        self.projection = runtime_projection(
            store.writes,
            self._projection_source,
            clock.now,
        )
        # Wakes the Agent's lane, which applies a change that waits, and its timeline.
        self.notify: Callable[[UUID], None] | None = None
        self.sender_lookup: SenderLookup | None = None
        self.standing_context: Callable[[UUID], HostedMemory] | None = None
        self.admit_change: Callable[[UUID], Awaitable[bool]] | None = None
        self.check_model: CheckModel | None = None
        self.revisions: dict[UUID, HostHarnessAdapter] = {}
        self.sessions: dict[HarnessSession, HostHarnessAdapter] = {}
        self.retire_session: Callable[[UUID], Awaitable[None]] | None = None
        self.locks: dict[UUID, asyncio.Lock] = {}
        # One change at a time reads what an Agent runs on and replaces it. Apart from `locks`, which
        # a lane holds while it waits for the harness: a request during a turn does not wait for that.
        self._changing: dict[UUID, asyncio.Lock] = {}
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
        # What waits for the end of a turn, as the status reads show it.
        self.waiting: WatchedDict[UUID, RosterPendingRuntime] = WatchedDict(
            store.writes.changes.mark
        )
        for agent in store.saved.keys() & store.entries.keys():
            self._show_waiting(agent)

    def prepare_birth(self, entry: AgentConfig) -> HostHarnessConfig | None:
        """Build a born Agent's launch settings before it activates: an external CLI profile,
        or None once the built-in Meiva Harness launch configuration is prepared."""
        if not is_built_in(entry.harness):
            return self.make_settings(entry)
        install = None if self.prepare_meiva_harness is None else self.prepare_meiva_harness(entry)
        if install is None:
            raise ValueError("Meiva Harness is not configured on this host")
        install()
        return None

    def register_birth(self, entry: AgentConfig, settings: HostHarnessConfig | None) -> None:
        agent = entry.agent
        if settings is not None:
            self.initial.register_birth(agent, settings)
            self.settings[agent] = settings
        if (model := _model(entry if settings is None else settings)) is not None:
            self.models[agent] = model
        pin = self.store.pin(agent)
        if pin is not None and is_built_in(pin.harness) and pin.model is not None:
            self.models[agent] = LiveHostModel(
                model=pin.model, reasoning_effort=pin.reasoning_effort
            )
        self._show_waiting(agent)

    def live_model(self, entry: AgentConfig) -> LiveHostModel | None:
        """The model and effort the Agent runs on. The client that runs a Bridge Agent says them,
        and the registry records that; for any other they are what this Host set."""
        return _model(entry) if entry.runner is Runner.BRIDGE else self.models.get(entry.agent)

    def running_model(self, entry: AgentConfig) -> str | None:
        """The model the Agent runs on. Where the Host sets none itself, the one last recorded."""
        live = self.live_model(entry)
        if live is not None:
            return live.model
        return None if entry.agent in self.settings else entry.model

    def forget(self, agent: UUID) -> None:
        """Drop an Agent that now lives on another Host."""
        self.initial.forget(agent)
        _ = self.revisions.pop(agent, None)
        _ = self.settings.pop(agent, None)
        _ = self.models.pop(agent, None)
        _ = self.waiting.pop(agent, None)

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

    def _change_lock(self, agent: UUID) -> asyncio.Lock:
        return self._changing.setdefault(agent, asyncio.Lock())

    def next_harness(self, agent: UUID, current: Harness) -> Harness:
        """The harness of the Agent's next turn."""
        change = None if self.store.superseded(agent) else self.store.pending(agent)
        return current if change is None else self._target(agent, change)

    def _target(self, agent: UUID, change: PendingRuntime) -> Harness:
        base = self.store.entries[agent].harness
        return base if change.target is None else change.target.harness or base

    # meiva:note
    # The change that `request` asks for, on top of the one that waits: without a harness it keeps
    # the next turn's, and a switch that was asked for already stays the same switch, with its letter
    # unless there is a new one.
    def _change(
        self,
        agent: UUID,
        request: UserConfigure,
        current: Harness,
        *,
        reason: str,
        handing_over: bool,
    ) -> PendingRuntime:
        override = request.override
        waiting = None if self.store.superseded(agent) else self.store.pending(agent)
        following = self.next_harness(agent, current)
        if override is not None:
            override = override.model_copy(update={"harness": override.harness or following})
        change = PendingRuntime(
            revision=fresh_agent(self.clock).hex, target=override, handing_over=handing_over
        )
        target = self._target(agent, change)
        if target == current:
            if request.message is not None:
                raise ValueError("A restart letter requires a harness switch")
            return change
        if waiting is not None and waiting.transition is not None and target == following:
            return PendingRuntime(
                revision=change.revision,
                target=override,
                transition=waiting.transition,
                message=waiting.message if request.message is None else request.message,
                handing_over=handing_over or waiting.handing_over,
            )
        transition = HarnessTransition(
            from_harness=current,
            to_harness=target,
            reason=reason,
            decided_at=self.clock.now(),
            wake=True,
        )
        return change.model_copy(update={"transition": transition, "message": request.message})

    def _show_waiting(self, agent: UUID, problem: str | None = None) -> None:
        change = self.store.pending(agent)
        if change is None:
            _ = self.waiting.pop(agent, None)
            return
        settings = self.store.entries[agent] if change.target is None else change.target
        self.waiting[agent] = RosterPendingRuntime(
            harness=self._target(agent, change),
            model=settings.model,
            reasoning_effort=settings.reasoning_effort,
            problem=problem,
        )

    def _require_usable(self, agent: UUID, change: PendingRuntime) -> None:
        """Refuse now what could not be applied at the end of the turn either."""
        base = self.store.entries[agent]
        entry = self.store.effective(agent, pin_for(base, change, self.store.pin(agent)))
        if not is_built_in(entry.harness):
            _ = self.make_settings(entry)
            return
        if entry.model is None:
            raise ValueError("Meiva Harness requires a configured model")
        _ = self._prepare_built_in(entry)

    def _prepare_built_in(self, entry: AgentConfig) -> Callable[[], None]:
        if entry.meiva_harness is None:
            raise ValueError("This Agent has no Meiva Harness thread, so it cannot switch to it")
        try:
            install = (
                None if self.prepare_meiva_harness is None else self.prepare_meiva_harness(entry)
            )
        except OSError as exc:
            raise ValueError(f"The Meiva Harness could not be prepared: {exc}") from exc
        if install is None:
            raise ValueError("The Meiva Harness could not be prepared for this model")
        return install

    def _basis(self, agent: UUID) -> _Basis:
        current = self.active_harness(agent)
        if current is None:
            raise RuntimeConflictError("Agent is not active on this Host")
        return _Basis(current, self.store.saved.get(agent))

    # meiva:note
    # Whether a model is offered depends on the harness it would run on, and for a request without one
    # that is the harness of the change that waits. The check takes a while and holds nothing up, so
    # what it went by may have changed when it is done; the request is then checked again.
    async def _request(
        self,
        agent: UUID,
        request: UserConfigure,
        commit: Callable[[UserConfigure, _Basis], Awaitable[bool]],
    ) -> None:
        while True:
            basis = self._basis(agent)
            if await commit(await self._checked(agent, request, basis.harness), basis):
                return

    async def _queue(
        self,
        agent: UUID,
        request: UserConfigure,
        basis: _Basis,
        *,
        reason: str,
        handing_over: bool = False,
    ) -> bool:
        """Save a change for the end of the running turn; False if `basis` is no longer so."""
        async with self._change_lock(agent):
            if self._basis(agent) != basis:
                return False
            change = self._change(
                agent, request, basis.harness, reason=reason, handing_over=handing_over
            )
            await asyncio.to_thread(self._require_usable, agent, change)
            await asyncio.to_thread(self.store.queue, agent, change)
            self._show_waiting(agent)
        if self.notify is not None:
            self.notify(agent)
        return True

    async def restart(self, agent: UUID, request: RestartSelf) -> None:
        """The Agent hands its work to another harness when its turn ends."""
        current, overlay = self.active_harness(agent), request.config_overlay
        if current is None or current is overlay.harness:
            raise ValueError("Self restart requires a different available harness")
        override = RuntimePin(
            harness=overlay.harness,
            model=overlay.llm_model,
            reasoning_effort=overlay.reasoning_effort,
        )
        change = UserConfigure(agent=agent, override=override, message=request.message)
        await asyncio.to_thread(self.store.require_hosted, agent)

        async def commit(checked: UserConfigure, basis: _Basis) -> bool:
            reason = "the Agent requested a switch at turn end"
            return await to_its_end(
                self._queue(agent, checked, basis, reason=reason, handing_over=True)
            )

        await self._request(agent, change, commit)

    def hands_over(self, agent: UUID) -> bool:
        change = self.store.pending(agent)
        return change is not None and change.handing_over

    # meiva:note
    # Apply the change that waits, between two turns. False: it could not be stored or the session
    # not be closed, so the turn waits and the lane tries again. A change that is refused now is over:
    # the Agent works on with what it has and is told why. Nothing waits after True.
    async def admit(self, agent: UUID, roster: dict[UUID, Harness]) -> bool:
        if self.store.pending(agent) is None:
            return True
        async with self._change_lock(agent):
            change = self.store.pending(agent)
            if change is None:
                return True
            try:
                self.store.require_latest(agent)
                if change.transition is not None and change.target is not None:
                    # The harness it leaves works; the other one may have stopped working since.
                    # It was offered when the change was saved: only a refusal takes that back.
                    with suppress(CatalogueUnreadError):
                        _ = await self._offered(agent, change.target, change.transition.to_harness)
                try:
                    await self._apply(agent, change, roster)
                except (RuntimeConflictError, NotCurrentHostError) as error:
                    self._report(agent, error)
                    return False
            except (OSError, SQLiteError) as error:
                self._report(agent, error)
                return False
            except ValueError as error:
                return await self._give_up(agent, change, error)
        return True

    async def _give_up(self, agent: UUID, change: PendingRuntime, refusal: ValueError) -> bool:
        """End a change that is refused, and tell the Agent, whose timeline shows it too."""
        logger.warning("Agent {} keeps its settings: {}", agent, refusal)
        notice = InboundRequest(
            agent=agent,
            principal=OriginPrincipal("system"),
            operation_key=OperationKey(f"runtime-change:{change.revision}"),
            kind=InboxKind.SYSTEM_NOTICE,
            content=(
                "The settings that were saved for your next turn could not be applied, so you go on "
                f"with those you have. {refusal}"
            ),
            # An Agent that ended its turn for its successor has to go on by itself.
            payload_json=None if change.handing_over else QUIET_NOTICE_PAYLOAD,
        )
        try:
            _ = await asyncio.to_thread(self.store.writes.store_notice, notice)
            await asyncio.to_thread(self.store.drop, agent)
        except (NotCurrentHostError, OSError, SQLiteError) as error:
            self._report(agent, error)
            return False
        self._show_waiting(agent)
        return True

    def _report(self, agent: UUID, error: Exception) -> None:
        problem = str(error) or type(error).__name__
        shown = self.waiting.get(agent)
        if shown is None or shown.problem != problem:
            logger.warning("Agent {} waits for its new settings: {}", agent, problem)
            self._show_waiting(agent, problem)

    async def _activate_pin(
        self,
        agent: UUID,
        pin: StoredRuntimePin | None,
        change: PendingRuntime,
        *,
        switched: bool,
    ) -> None:
        transition = None if pin is None else pin.transition
        request = None
        if switched and transition is not None:
            request = await prepare_handoff(
                self.projection, agent, transition, change.message, change.revision
            )
        await self._retire_for_switch(agent)
        if switched:
            pin = await asyncio.to_thread(switch_handoff, self.store.writes, agent, pin, request)
        await asyncio.to_thread(self.store.save, agent, pin, switched=switched)
        self._show_waiting(agent)
        if switched and self.notify is not None:
            self.notify(agent)

    async def _swap(
        self, agent: UUID, pin: StoredRuntimePin | None, change: PendingRuntime
    ) -> HostHarnessConfig:
        old = self.active_harness(agent)
        pin = (
            pin.model_copy(update={"harness": old})
            if pin is not None and pin.harness is None
            else pin
        )
        profile = self.make_settings(self.store.effective(agent, pin))
        new_adapter = self.make_adapter({agent: profile})
        await self._activate_pin(agent, pin, change, switched=profile.harness != old)
        self.revisions[agent] = new_adapter
        self.settings[agent] = profile
        return profile

    async def _retire_for_switch(self, agent: UUID) -> None:
        await asyncio.to_thread(self.store.check_idle, agent)
        if self.retire_session is not None:
            await self.retire_session(agent)
        await asyncio.to_thread(self.store.check_idle, agent)

    async def configure(
        self, agent: UUID, request: UserConfigure, roster: dict[UUID, Harness]
    ) -> None:
        """Change what an Agent runs on: at once, or at the end of the turn that runs."""

        async def commit(checked: UserConfigure, basis: _Basis) -> bool:
            return await to_its_end(self._commit(agent, checked, basis, roster))

        await self._request(agent, request, commit)

    async def _commit(
        self, agent: UUID, request: UserConfigure, basis: _Basis, roster: dict[UUID, Harness]
    ) -> bool:
        reason = "the user requested a harness switch"
        if not self.store.busy(agent):
            async with self.locks.setdefault(agent, asyncio.Lock()):
                # A turn may have started while this waited for the lane.
                if not self.store.busy(agent):
                    async with self._change_lock(agent):
                        if self._basis(agent) != basis:
                            return False
                        change = self._change(
                            agent, request, basis.harness, reason=reason, handing_over=False
                        )
                        await self._apply(agent, change, roster)
                    return True
        return await self._queue(agent, request, basis, reason=reason)

    async def _apply(
        self, agent: UUID, change: PendingRuntime, roster: dict[UUID, Harness]
    ) -> None:
        base = self.store.entries[agent]
        target = self._target(agent, change)
        pin = pin_for(base, change, self.store.pin(agent))
        if is_built_in(target):
            if pin is None:
                pin = StoredRuntimePin(harness=target, model=base.model)
            install = await asyncio.to_thread(
                self._prepare_built_in, self.store.effective(agent, pin)
            )
            await self._swap_built_in(agent, pin, change, roster)
            install()
            return
        profile = await self._swap(agent, pin, change)
        self._publish(agent, profile, roster)

    def _publish(
        self,
        agent: UUID,
        profile: HostHarnessConfig,
        roster: dict[UUID, Harness],
    ) -> None:
        roster[agent] = profile.harness
        model = _model(profile)
        if model is None:
            _ = self.models.pop(agent, None)
        else:
            self.models[agent] = model

    async def _swap_built_in(
        self,
        agent: UUID,
        pin: StoredRuntimePin,
        change: PendingRuntime,
        roster: dict[UUID, Harness],
    ) -> None:
        if pin.model is None:
            raise ValueError("Meiva requires an explicit model")
        await self._activate_pin(agent, pin, change, switched=not is_built_in(roster[agent]))
        _ = self.revisions.pop(agent, None)
        roster[agent] = DEFAULT_HARNESS
        self.models[agent] = LiveHostModel(model=pin.model, reasoning_effort=pin.reasoning_effort)

    async def _offered(self, agent: UUID, pin: RuntimePin, current: Harness) -> RuntimePin:
        """The pin with its model as this host's catalogue names it, or a refusal."""
        if self.check_model is None:
            return pin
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
        return pin.model_copy(update={"model": model, "reasoning_effort": effort})

    async def _checked(
        self, agent: UUID, request: UserConfigure, current: Harness
    ) -> UserConfigure:
        if request.override is None:
            return request
        following = self.next_harness(agent, current)
        override = await self._offered(agent, request.override, following)
        return request.model_copy(update={"override": override})

    async def route(self, raw: bytes, roster: dict[UUID, Harness]) -> tuple[int, bytes, str]:
        try:
            request = UserConfigure.model_validate_json(raw)
            agent = request.agent
            if agent not in roster:
                return json_response(404, {"error": "Agent is not active on this Host"})
            await asyncio.to_thread(self.store.require_hosted, agent)
            await self.configure(agent, request, roster)
            model, waiting = self.models.get(agent), self.waiting.get(agent)
            return json_response(
                200,
                {
                    "agent": str(agent),
                    "harness": roster[agent].value,
                    "host_model": None if model is None else model.model_dump(),
                    "pending_runtime": None if waiting is None else waiting.model_dump(mode="json"),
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
    harness: RuntimeHarnesses, roster: dict[UUID, Harness]
) -> Callable[[bytes], Awaitable[tuple[int, bytes, str]]]:
    return partial(harness.route, roster=roster)
