"""An Agent that moved here spawns children at once, without a restart of this Host."""

from __future__ import annotations

import asyncio
from itertools import count
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig
from meiva_meta_harness.agent_host.moving.tests.move_hosts import Direct, Machine, two_hosts
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    alone_alias_at_birth,
    fixture_fleet,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls

_CHILD = UUID("0190a000-0000-7000-8000-000000000999")
_SPAWN = SpawnAgent(prompt=None, label="child", model="any", harness=Harness.CLAUDE_CODE)


def _births(machine: Machine, stop: asyncio.Event) -> ManagedBirthService:
    children = machine.meiva_home / "child-workspaces"
    children.mkdir(mode=0o700)
    config = HostConfig(
        node=machine.name,
        cluster=CLUSTER,
        port=1,
        agents=list(machine.registry.entries()),
        claude=Path("/usr/bin/false").resolve(),
        workspace_root=children,
        enable_sdk=True,
    )
    state = prepare_managed_birth(config, registry=machine.registry, meiva_home=machine.meiva_home)
    assert state is not None
    fleet = fixture_fleet(machine.home / "state", node=machine.name)
    return ManagedBirthService(
        state,
        machine.writes,
        fleet,
        alone_alias_at_birth(fleet),
        system_clock().now,
        lambda: _CHILD,
        machine.workers.register,
        stop,
        active=machine.workers.active,
        peer_nodes=frozenset({"alpha", "beta"} - {machine.name}),
        current_harness=machine.workers.roster.get,
    )


async def test_a_moved_agent_spawns_a_child_on_its_new_host(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        stop = asyncio.Event()
        births = {machine.name: _births(machine, stop) for machine in (alpha, beta)}
        await alpha.source.move(AGENT, "beta", "more memory", Direct(beta.target), print)

        assert births["beta"].allows_parent(AGENT)
        child, _ = await births["beta"].create_child(AGENT, _SPAWN)

        entry = beta.registry.entry(child)
        assert entry is not None and entry.parent == AGENT
        assert child in beta.workers.active
        # The Host it left lets it spawn nothing there any more.
        assert not births["alpha"].allows_parent(AGENT)


async def test_a_moved_agent_spawns_a_child_on_another_host(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        stop = asyncio.Event()
        births = {machine.name: _births(machine, stop) for machine in (alpha, beta)}
        await alpha.source.move(AGENT, "beta", "more memory", Direct(beta.target), print)
        nonces = count()

        async def no_attached_status(_agent: UUID) -> None:
            return None

        def calls(machine: Machine) -> AgentPeerCalls:
            return AgentPeerCalls(
                machine.writes,
                machine.delivery,
                lambda: f"nonce-{next(nonces)}",
                exchange=to_alpha,
                remote_birth=births[machine.name].create_remote_child,
                read_attached_status=no_attached_status,
            )

        async def to_alpha(packet: AgentMessagePacket) -> AgentMessagePacket:
            return await calls(alpha).receive(packet)

        request = births["beta"].authorize_remote_spawn(AGENT, _SPAWN)
        child, _ = await calls(beta).spawn_remote(AGENT, "alpha", request)

        entry = alpha.registry.entry(child)
        assert entry is not None and entry.parent == AGENT
        assert child in alpha.workers.active
