"""Two Hosts on real files and databases, each running its Agents on the fake Claude CLI."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID, uuid4

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.clock.tests.fakes import system_clock
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    PreviousTurn,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_driver import (
    HostDrivers,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import RecordProfile
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
)
from meiva_meta_harness.agent_host.moving.contracts import (
    AbandonReply,
    AbandonRequest,
    ActivateReply,
    ActivateRequest,
    CheckReply,
    CheckRequest,
)
from meiva_meta_harness.agent_host.moving.source import SourceHost
from meiva_meta_harness.agent_host.moving.target import TargetHost
from meiva_meta_harness.agent_host.transfer.manifest import Root
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_CLI = Path(__file__).parents[2] / "invocation" / "provider" / "tests" / "host_claude_cli.py"


@dataclass(frozen=True)
class Machine:
    name: str
    user_home: Path
    meiva_home: Path
    writes: HostLocalWrites
    registry: HostRegistry
    workers: BirthWorkers
    shells: HostShells
    delivery: DeliveryService
    source: SourceHost
    target: TargetHost

    @property
    def home(self) -> Path:
        return self.meiva_home / "host"

    @property
    def claude_home(self) -> Path:
        return self.user_home / ".claude"

    def agent_db(self, agent: UUID = AGENT) -> Path:
        return self.home / "state" / "agents" / str(agent) / "agent.db"

    def accept(self, text: str) -> int:
        request = InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            InboxKind.USER,
            text,
        )
        return self.writes.accept(request).receipt.inbox_id

    def records(self, workspace: Path) -> str:
        slug = "".join(c if c.isalnum() else "-" for c in str(workspace))
        found = (self.claude_home / "projects" / slug).glob("*.jsonl")
        return "\n".join(path.read_text(encoding="utf-8") for path in found)


def _machine(root: Path, name: str, tasks: asyncio.TaskGroup, stop: asyncio.Event) -> Machine:
    user_home, meiva_home = root / name / "user", root / name / "meiva"
    home = meiva_home / "host"
    for directory in (user_home / ".claude", home / "state" / "agents"):
        directory.mkdir(parents=True)
    stub = root / name / "claude"
    _ = stub.write_text(f"#!{sys.executable}\n{_CLI.read_text(encoding='utf-8')}", encoding="utf-8")
    stub.chmod(0o700)
    loop = asyncio.get_running_loop()
    inbox = QueueWake(loop)
    node = HostLocalNode(
        home / "state" / "agents",
        home / "state" / "host.db",
        CLUSTER,
        frozenset({"alpha", "beta"}),
        name,
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _principal, _target: True, inbox)
    clock = system_clock()
    registry = HostRegistry(home, darwin=False, now=clock.now)
    registry.seed(source_sha256="fixture")
    registry.load()
    config = HostConfig(node=name, cluster=CLUSTER, port=1, claude=stub)

    def settings(entry: AgentConfig) -> HostHarnessConfig:
        return HostHarnessConfig(
            Harness.CLAUDE_CODE,
            entry.workspace,
            {"HOME": str(user_home)},
            stub,
            user_home / ".claude",
            meiva_home=meiva_home,
            settings=prompt_settings(),
        )

    def adapter(configs: object) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            cast("dict[UUID, HostHarnessConfig]", configs),
            writes,
            clock=clock,
            input_context=input_context(writes, clock),
        )

    store = RuntimeStore(writes, config, registry.agents)
    harnesses = RuntimeHarnesses(store, adapter({}), {}, settings, adapter, clock)
    meiva = MeivaHarnessSessions(
        lambda _: None, writes, clock=clock, input_context=input_context(writes, clock)
    )

    def profile(agent: UUID, harness: str) -> RecordProfile:
        found = harnesses.settings[agent]
        return RecordProfile(
            found.harness.value, provider_home=found.provider_home, workspace=found.workspace
        )

    driver = HostDrivers(
        writes,
        harnesses,
        meiva,
        RecordedCallBooks(writes, load_price_book(), booked_from=clock.now()),
        profile,
    )

    async def previous_turn(agent: UUID) -> PreviousTurn | None:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            turn = latest_projected_turn(conn)
        return None if turn is None else PreviousTurn(turn.result, None)

    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        previous_turn=previous_turn,
        admit=driver.ready,
    )
    harnesses.store.running = delivery.busy
    # Nothing a move does reads the Host process.
    workers = BirthWorkers(
        tasks,
        cast("HostProcess", None),
        home,
        writes,
        stop,
        set(),
        inbox,
        harnesses,
        delivery,
        {},
        set(),
    )
    shells = HostShells(writes, home, clock.now)
    shells.open()
    aliases = FleetAliasStore(
        home / "state" / "host.db", name, darwin=False, timeout_s=5, clock=time.time
    )
    roots = {
        Root.HOST_HOME: home,
        Root.MEIVA_HOME: meiva_home,
        Root.CLAUDE_HOME: user_home / ".claude",
        Root.CODEX_HOME: user_home / ".codex",
    }
    return Machine(
        name,
        user_home,
        meiva_home,
        writes,
        registry,
        workers,
        shells,
        delivery,
        SourceHost(workers, registry, shells, roots, "commit", uuid4, aliases),
        TargetHost(workers, registry, shells, roots, "commit", config, aliases),
    )


@asynccontextmanager
async def two_hosts(tmp_path: Path) -> AsyncGenerator[tuple[Machine, Machine]]:
    """`alpha`, which has AGENT and runs it, and `beta`, which does not."""
    root = tmp_path.resolve()
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        alpha = _machine(root, "alpha", tasks, stop)
        beta = _machine(root, "beta", tasks, stop)
        workspace = alpha.meiva_home / "spawned-workspaces" / str(AGENT)
        workspace.mkdir(parents=True)
        entry = AgentConfig(agent=AGENT, workspace=workspace, activate=True)
        alpha.registry.register(entry)
        await alpha.workers.register(entry)
        try:
            with (
                alpha.writes.changes.hear_commits(alpha.home / "state"),
                beta.writes.changes.hear_commits(beta.home / "state"),
            ):
                yield alpha, beta
        finally:
            stop.set()
            for machine in (alpha, beta):
                machine.delivery.wake_all()
                machine.workers.inbox.stop()


class Direct:
    """The target reached in this process, with a fault to raise at one of its calls."""

    def __init__(self, target: TargetHost, *, fail: str = "", after: bool = False) -> None:
        self.target, self.fail, self.after = target, fail, after

    def _raise(self, name: str, *, after: bool) -> None:
        if self.fail == name and self.after == after:
            raise ConnectionError(f"the reply of {name} was lost" if after else f"{name} failed")

    async def check(self, request: CheckRequest) -> CheckReply:
        self._raise("check", after=False)
        reply = await self.target.check(request)
        self._raise("check", after=True)
        return reply

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        self._raise("receive", after=False)
        await self.target.receive(transfer_id, bundle)
        self._raise("receive", after=True)

    async def activate(self, request: ActivateRequest) -> ActivateReply:
        self._raise("activate", after=False)
        reply = await self.target.activate(request)
        self._raise("activate", after=True)
        return reply

    async def abandon(self, request: AbandonRequest) -> AbandonReply:
        self._raise("abandon", after=False)
        return await self.target.abandon(request)
