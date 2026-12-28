"""Children of an Agent that moved, and what is said of an Agent whose birth was not finished."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Generator
from contextlib import ExitStack, closing, contextmanager
from errno import EEXIST
from itertools import count
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import PeerMessageExchange
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    UnfinishedBirthError,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig
from meiva_meta_harness.agent_host.moving.tests.move_hosts import Direct, Machine, two_hosts
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    alone_alias_at_birth,
    fixture_fleet,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls

_CHILD = UUID("0190a000-0000-7000-8000-000000000999")
_SPAWN = SpawnAgent(prompt=None, label="child", model="any", harness=Harness.CLAUDE_CODE)
_SHOWN_WITH_PROMPT = _SPAWN.model_copy(update={"prompt": "the task", "display_to_user": True})


async def _no_attached_status(_agent: UUID) -> None:
    return None


@contextmanager
def _locked(database: Path) -> Generator[None]:
    """Another writer holds `database`, longer than the Host waits for it."""
    with closing(sqlite3.connect(database, isolation_level=None)) as holder:
        _ = holder.execute("BEGIN IMMEDIATE")
        yield


def _births(
    machine: Machine,
    stop: asyncio.Event,
    alias_at_birth: Callable[[UUID], Awaitable[int | None]] | None = None,
) -> ManagedBirthService:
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
        alias_at_birth or alone_alias_at_birth(fleet),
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


def _remote_calls(
    machine: Machine,
    births: ManagedBirthService,
    exchange: PeerMessageExchange | None = None,
) -> AgentPeerCalls:
    return AgentPeerCalls(
        machine.writes,
        machine.delivery,
        lambda: "nonce",
        exchange=exchange,
        external_birth=births.create_external_child,
        read_attached_status=_no_attached_status,
    )


async def _spawn_on_alpha(
    alpha: Machine, beta: Machine, births: ManagedBirthService, spawn: SpawnAgent, *, remote: bool
) -> tuple[tuple[UUID, int | None], bytes | None]:
    """A child for `AGENT` on alpha, asked for there or from beta, and what alpha replied to beta."""
    if not remote:
        return await births.create_child(AGENT, spawn), None
    replies: list[bytes] = []

    async def to_alpha(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = await _remote_calls(alpha, births).receive(packet)
        replies.append(reply.body)
        return reply

    # The external spawner needs no Agent of its own on beta.
    calls = _remote_calls(beta, births, to_alpha)
    child = await calls.spawn_remote_external(AGENT, "alpha", spawn)
    return child, replies[0]


def _prompts(machine: Machine) -> list[str]:
    with machine.writes.local_turn_transaction(_CHILD, write=False) as (conn, _):
        return [fact.content for fact in read_inbound_facts(conn, _CHILD, after_id=0, limit=10)]


@pytest.mark.parametrize("remote", [False, True])
async def test_a_child_that_could_not_start_is_named_to_its_parent(
    tmp_path: Path, remote: bool
) -> None:
    """Its registry row is committed before it starts, so the parent must not spawn it again."""
    async with two_hosts(tmp_path) as (alpha, beta):
        births = _births(alpha, asyncio.Event())
        blocked = alpha.writes.node.agent_state_dir / str(_CHILD)
        _ = blocked.write_text("a file where its state directory belongs", encoding="utf-8")
        with pytest.raises(UnfinishedBirthError) as failed:
            _ = await _spawn_on_alpha(alpha, beta, births, _SPAWN, remote=remote)

        assert failed.value.agent == _CHILD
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


@pytest.mark.parametrize("remote", [False, True])
async def test_a_child_whose_prompt_could_not_be_stored_is_named_to_its_parent(
    tmp_path: Path, remote: bool
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        with ExitStack() as held:

            async def lock_its_database(child: UUID) -> int | None:
                # The step between the start and the prompt.
                database = alpha.writes.node.agent_state_dir / str(child) / "agent.db"
                held.enter_context(_locked(database))
                return None

            births = _births(alpha, asyncio.Event(), lock_its_database)
            with pytest.raises(UnfinishedBirthError) as failed:
                _ = await _spawn_on_alpha(alpha, beta, births, _SHOWN_WITH_PROMPT, remote=remote)

        assert failed.value.agent == _CHILD
        assert str(failed.value) == (
            f"agent {_CHILD} was created on Host alpha and runs, but its first messages were not "
            "all stored: database is locked. Send it a message instead of creating it again."
        )
        assert _CHILD in alpha.workers.active
        assert _prompts(alpha) == []


@pytest.mark.parametrize("remote", [False, True])
async def test_a_child_that_got_no_alias_still_gets_its_prompt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, remote: bool
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        fleet = fixture_fleet(alpha.home / "state", node="alpha")

        async def claim_from_a_locked_database(child: UUID) -> int | None:
            with _locked(alpha.home / "state" / "host.db"):
                return await alone_alias_at_birth(fleet)(child)

        births = _births(alpha, asyncio.Event(), claim_from_a_locked_database)
        child, reply = await _spawn_on_alpha(alpha, beta, births, _SHOWN_WITH_PROMPT, remote=remote)

        assert child == (_CHILD, None)
        assert _prompts(alpha) == ["the task"]
        assert f"Agent {_CHILD} got no alias at its birth: database is locked" in caplog.messages
        if reply is not None:
            # As every Host without `unfinished` reads it: that field is sent only when it is set.
            assert set(TypeAdapter(dict[str, object]).validate_json(reply)) == {
                "attempt",
                "agent",
                "alias",
            }
