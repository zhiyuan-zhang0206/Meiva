"""Children of an Agent that moved, and what is said of an Agent whose start here failed."""

from __future__ import annotations

import asyncio
from errno import EEXIST
from itertools import count
from pathlib import Path
from uuid import UUID

import pytest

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
from meiva_meta_harness.domain.birth.spawn_refusal import SpawnRefusedError
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.fleet.agents.agent_call_wire import AGENT_SPAWN, RemoteSpawnCall
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls

_CHILD = UUID("0190a000-0000-7000-8000-000000000999")
_SPAWN = SpawnAgent(prompt=None, label="child", model="any", harness=Harness.CLAUDE_CODE)


async def _no_attached_status(_agent: UUID) -> None:
    return None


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

        def calls(machine: Machine) -> AgentPeerCalls:
            return AgentPeerCalls(
                machine.writes,
                machine.delivery,
                lambda: f"nonce-{next(nonces)}",
                exchange=to_alpha,
                remote_birth=births[machine.name].create_remote_child,
                read_attached_status=_no_attached_status,
            )

        async def to_alpha(packet: AgentMessagePacket) -> AgentMessagePacket:
            return await calls(alpha).receive(packet)

        request = births["beta"].authorize_remote_spawn(AGENT, _SPAWN)
        child, _ = await calls(beta).spawn_remote(AGENT, "alpha", request)

        entry = alpha.registry.entry(child)
        assert entry is not None and entry.parent == AGENT
        assert child in alpha.workers.active


@pytest.mark.parametrize("remote", [False, True])
async def test_a_child_that_could_not_start_is_named_to_its_parent(
    tmp_path: Path, remote: bool
) -> None:
    """Its registry row is committed before it starts, so the parent must not spawn it again."""
    async with two_hosts(tmp_path) as (alpha, beta):
        births = {machine.name: _births(machine, asyncio.Event()) for machine in (alpha, beta)}
        blocked = alpha.writes.node.agent_state_dir / str(_CHILD)
        _ = blocked.write_text("a file where its state directory belongs", encoding="utf-8")
        if remote:
            host = AgentPeerCalls(
                alpha.writes,
                alpha.delivery,
                lambda: "nonce",
                remote_birth=births["alpha"].create_remote_child,
                read_attached_status=_no_attached_status,
            )
            call = RemoteSpawnCall(
                nonce="nonce", label="child", model="any", harness=Harness.CLAUDE_CODE
            )
            packet = AgentMessagePacket(
                "beta", "alpha", AGENT, AGENT_SPAWN, call.model_dump_json().encode()
            )
            with pytest.raises(SpawnRefusedError) as failed:
                _ = await host.receive(packet)
        else:
            with pytest.raises(NotCurrentHostError) as failed:
                _ = await births["alpha"].create_child(AGENT, _SPAWN)

        assert str(failed.value) == (
            f"agent {_CHILD} is on Host alpha, which has not started it: "
            f"it could not start: [Errno {EEXIST}] File exists: '{blocked}'"
        )
        entry = alpha.registry.entry(_CHILD)
        assert entry is not None
        assert _CHILD not in alpha.workers.active
        assert "File exists" in alpha.writes.unstarted[_CHILD].reason

        # What was in the way is gone: asked again, as a move does, the same Agent starts.
        blocked.unlink()
        await alpha.workers.register(entry)
        assert _CHILD in alpha.workers.active
        assert _CHILD not in alpha.writes.unstarted
