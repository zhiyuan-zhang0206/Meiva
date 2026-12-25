"""Agents whose settings change, on a Host of their own; no harness is launched."""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    StoredRuntimePin,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import (
    MeivaHarnessConfigs,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import fixture_host
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.meiva_config_fixture import (
    meiva_config,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


def claude_agent(tmp_path: Path, writes: HostLocalWrites) -> RuntimeHarnesses:
    """The runtime of one Claude Code Agent whose harness is never launched."""
    return _runtime(tmp_path, writes, Harness.CLAUDE_CODE)


def meiva_agent(
    tmp_path: Path, writes: HostLocalWrites, launches: MeivaHarnessConfigs
) -> RuntimeHarnesses:
    """The same for an Agent on the built-in harness, which launches from `launches`."""
    harnesses = _runtime(tmp_path, writes, Harness.MEIVA)
    harnesses.prepare_meiva_harness = launches.prepare
    install = launches.prepare(harnesses.store.effective(AGENT, harnesses.store.pin(AGENT)))
    assert install is not None
    install()
    return harnesses


def _runtime(tmp_path: Path, writes: HostLocalWrites, harness: Harness) -> RuntimeHarnesses:
    clock, built_in = system_clock(), harness is Harness.MEIVA
    executable = tmp_path / "never-launched"
    entry = AgentConfig(
        agent=AGENT,
        workspace=tmp_path,
        activate=True,
        harness=harness,
        meiva_harness=MeivaHarnessProfile(delivery="prefix") if built_in else None,
        model="born" if built_in else None,
    )
    config = HostConfig(
        node=writes.node.local_node,
        cluster=writes.node.cluster_id,
        agents=[entry],
        claude=executable,
        codex=executable,
        meiva_harness_executable=executable,
        port=1,
    )

    def settings(entry: AgentConfig) -> HostHarnessConfig:
        return HostHarnessConfig(
            entry.harness,
            tmp_path,
            {"HOME": str(tmp_path)},
            executable,
            tmp_path,
            meiva_home=tmp_path,
            settings=prompt_settings(),
            model=entry.model,
        )

    def adapter(profiles: dict[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            profiles, writes, clock=clock, input_context=input_context(writes, clock)
        )

    store = RuntimeStore(writes, config, {entry.agent: entry})
    store.load()
    profiles = {} if built_in else {AGENT: settings(store.effective(AGENT, store.pin(AGENT)))}
    return RuntimeHarnesses(
        store,
        adapter(profiles),
        profiles,
        settings,
        lambda changed: adapter(dict(changed)),
        clock,
    )


@dataclass
class RuntimeAgent:
    """An Agent whose harness is never launched; `running` says whether it is in a turn."""

    boot: Callable[[], RuntimeHarnesses]
    writes: HostLocalWrites
    launches: MeivaHarnessConfigs | None = None
    running: bool = True
    refused: str | None = None
    offers: dict[Harness, set[str]] | None = None
    checking: asyncio.Event = field(default_factory=asyncio.Event)
    answer: asyncio.Event = field(default_factory=asyncio.Event)
    harnesses: RuntimeHarnesses = field(init=False)
    roster: dict[UUID, Harness] = field(init=False)

    def __post_init__(self) -> None:
        self.harnesses = self.boot()
        harness = self.harnesses.active_harness(AGENT)
        assert harness is not None
        self.roster = {AGENT: harness}
        self.harnesses.store.running = lambda _agent: self.running
        self.harnesses.check_model = self._check
        self.answer.set()

    async def _check(
        self, harness: Harness, model: str | None, effort: str | None
    ) -> tuple[str, str | None]:
        self.checking.set()
        _ = await self.answer.wait()
        offered = self.offers is None or model in self.offers[harness]
        if model is None or model == self.refused or not offered:
            raise ValueError(f"model {model} is not offered")
        return model, effort

    async def configure(self, override: dict[str, str] | None, message: str | None = None) -> int:
        request = {"agent": str(AGENT), "override": override, "message": message}
        status, _, _ = await self.harnesses.route(json.dumps(request).encode(), self.roster)
        return status

    async def end_turn(self) -> bool:
        self.running = False
        return await self.harnesses.admit(AGENT, self.roster)

    def waiting(self) -> tuple[Harness, str | None, str | None] | None:
        shown = self.harnesses.waiting.get(AGENT)
        return None if shown is None else (shown.harness, shown.model, shown.reasoning_effort)

    def runs_on(self) -> tuple[Harness, str | None]:
        """What the Agent runs on: shown, stored and launched are the same at any time."""
        store = self.harnesses.store
        runs = self.roster[AGENT], self.harnesses.running_model(store.entries[AGENT])
        row = store.row(AGENT)
        pin = (
            None if row is None or row[0] is None else StoredRuntimePin.model_validate_json(row[0])
        )
        stored = store.effective(AGENT, pin)
        assert (stored.harness, stored.model) == runs
        launch = (
            self.launches.configs[AGENT]
            if self.launches is not None
            else self.harnesses.settings[AGENT]
        )
        assert launch.model == runs[1]
        assert isinstance(launch, MeivaHarnessConfig) or launch.harness is runs[0]
        return runs

    def next_boot(self) -> "RuntimeAgent":
        """The Agent as its Host finds it when it starts again."""
        return RuntimeAgent(self.boot, self.writes, self.launches)

    def notices(self) -> list[tuple[str, bool]]:
        """What the Agent was told, and whether it opens a turn."""
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            rows = TypeAdapter(list[tuple[str, str | None]]).validate_python(
                object_sequence(
                    conn.execute(
                        "SELECT content, payload_json FROM host_inbox WHERE kind = 'system_notice'"
                    ).fetchall()
                )
            )
        return [(content, payload is None) for content, payload in rows]

    def letter(self) -> str:
        pin = self.harnesses.store.pin(AGENT)
        assert pin is not None and pin.transition is not None
        assert pin.transition.inbox_id is not None
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            fact = read_inbound_fact(conn, AGENT, pin.transition.inbox_id)
        assert fact is not None and fact.payload_json is not None
        return fact.payload_json

    @asynccontextmanager
    async def lane(self, driver: ScriptedDriver) -> AsyncGenerator[DeliveryService]:
        """The lane of an Agent that is between two turns, put together as the Host does."""
        harnesses, stop = self.harnesses, asyncio.Event()

        async def admit(_agent: UUID) -> bool:
            return await harnesses.admit(AGENT, self.roster)

        delivery = DeliveryService(
            self.writes,
            system_clock(),
            driver,
            mint_selection=lambda: "turn",
            active_handoff=harnesses.active_handoff,
            admit=admit,
            pending_change=lambda _agent: harnesses.store.open_change(AGENT) is not None,
            holds_turn=lambda _agent: harnesses.store.waiting(AGENT) is not None,
            hands_over=harnesses.hands_over,
            agent_lock=lambda _agent: harnesses.locks.setdefault(AGENT, asyncio.Lock()),
        )
        harnesses.retire_session = delivery.quiesce
        harnesses.notify = lambda _agent: delivery.wake_all()
        lane = asyncio.create_task(delivery.run_inbox(AGENT, asyncio.Event(), stop))
        try:
            async with asyncio.timeout(10):
                yield delivery
        finally:
            driver.session.release_write.set()
            stop.set()
            await asyncio.wait_for(lane, 5)


def on_claude(tmp_path: Path) -> RuntimeAgent:
    writes = fixture_host(tmp_path)
    return RuntimeAgent(partial(claude_agent, tmp_path, writes), writes)


def on_meiva(tmp_path: Path) -> RuntimeAgent:
    writes, launched = fixture_host(tmp_path), meiva_config(tmp_path, tmp_path)
    launches = MeivaHarnessConfigs(lambda entry: replace(launched, model=entry.model or ""))
    return RuntimeAgent(partial(meiva_agent, tmp_path, writes, launches), writes, launches)
