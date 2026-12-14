import asyncio
import os
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.incarnation.owner_sdk import SpawnAgent
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import KEYS, public_key, signed_membership
from base.cluster.authority.peer_contract.trust import OPERATOR, AgentNumbering, body_digest
from services.agent_runner.agent_host.invocation.owner_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    ManagedBirthState,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    ChatBirthConfig,
    ManagedChatPermit,
    ScopedChatBirth,
    SignedDocument,
    managed_profile_digest,
    read_config,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_activity import (
    OperatorActivity,
    WorkerIdentity,
    managed_worker,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_relay import (
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_wire import (
    OperatorPeerGrant,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnNotSubmittedError,
    OwnerTurnResult,
)

from .birth_fixture import birth_fixture, birth_writer

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")
_SECOND_WORKER = UUID("0190a000-0000-7000-8000-000000000004")


def _managed_worker_fixture(
    tmp_path: Path,
) -> tuple[BirthRequest, AgentConfig, ManagedBirthState, datetime]:
    request, parent = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    unsigned = replace(
        signed_membership(), agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),))
    )
    membership = unsigned.signing_bytes()
    genesis = body_digest(membership)
    provider = tmp_path / "child-provider"
    provider.mkdir(mode=0o700)
    workspace = tmp_path / "child-workspaces"
    workspace.mkdir(mode=0o700)
    profile = ChatBirthConfig(
        harness=Harness.CLAUDE_CODE,
        model="child-model",
        executable=Path("/usr/bin/false").resolve(),
        workspace_root=workspace,
        provider_home=provider,
        node_key_file=request.key_file,
    )
    now = datetime(2026, 12, 13, tzinfo=UTC)
    permit = ManagedChatPermit(
        domain="meiva.managed-chat-birth-permit.v1",
        cluster=config.cluster,
        genesis_digest=genesis,
        node=config.node,
        node_public_key=public_key(KEYS["mini"]).hex(),
        deployment="1" * 40,
        profile_sha256=managed_profile_digest(profile),
        generation=0,
        kind=LinkKind.BIRTH,
        not_before=now,
        expires_at=now + timedelta(days=1),
        actions=("submit",),
        sdk_parents=(parent.agent,),
    )
    permit_bytes = permit.signing_bytes()
    config = config.model_copy(
        update={
            "genesis_digest": genesis,
            "membership": [
                SignedDocument(
                    payload=membership.decode(), signature=KEYS[OPERATOR].sign(membership).hex()
                )
            ],
            "chat_birth_profiles": (
                ScopedChatBirth(
                    profile=profile,
                    permit=SignedDocument(
                        payload=permit_bytes.decode(),
                        signature=KEYS[OPERATOR].sign(permit_bytes).hex(),
                    ),
                ),
            ),
        }
    )
    state = prepare_managed_birth(
        config, home=request.home, uid=os.geteuid(), deployment=permit.deployment
    )
    assert state is not None
    return request, parent, state, now


async def test_operator_live_agents_tracks_a_spawned_hidden_worker(tmp_path: Path) -> None:
    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home)
    roster = {parent.agent: parent.harness}
    identities: dict[UUID, WorkerIdentity] = {}

    async def register(entry: AgentConfig) -> None:
        assert entry.managed_birth is not None
        worker = managed_worker(entry.managed_birth, entry.model)
        assert worker is not None
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent, entry.chain())
        roster[entry.agent] = entry.harness
        identities[entry.agent] = worker

    worker_ids = iter((_BIRTH_AGENT, _SECOND_WORKER))
    birth = ManagedBirthService(
        state,
        writes,
        provisioned.trust,
        provisioned.aliases,
        lambda: now,
        lambda: next(worker_ids),
        register,
        asyncio.Event(),
    )
    activity = OperatorActivity(
        writes, roster, provisioned.aliases, lambda _agent, _gen: (), {}, identities
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    grant = OperatorPeerGrant(
        domain="meiva.operator-peer-grant.v1",
        cluster=state.config.cluster,
        ingress="mini",
        audience="mini",
        agent=parent.agent,
        generation=0,
        actions=("timeline",),
    )
    relay = OperatorRelay(
        writes, unused, (grant,), None, None, None, lambda: now, activity.read, activity.children
    )

    async def live_row() -> dict[str, object]:
        status, body, _ = await relay.live_roster(b"{}")
        assert status == 200
        payload = TypeAdapter(dict[str, object]).validate_json(body)
        (row,) = TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])
        assert row["agent"] == str(parent.agent)
        return row

    assert "subagents" not in await live_row()
    alias = await birth.create_child(
        parent.agent,
        SpawnAgent(
            prompt="Run checks", label="Checks", operation_key="worker", model="child-model"
        ),
        nullcontext,
    )
    running, finish = asyncio.Event(), asyncio.Event()

    async def execute(_turn: OwnerTurnInput) -> OwnerTurnResult:
        running.set()
        await finish.wait()
        raise OwnerTurnNotSubmittedError("End fixture turn")

    expected = {
        "agent": str(_BIRTH_AGENT),
        "alias": str(alias),
        "display_to_user": False,
        "harness": "claude_code",
        "label": "Checks",
        "last_active_at": "2026-12-13T00:00:00Z",
        "model": "child-model",
        "node": "mini",
    }
    turns = OwnerTurnExecutor(writes, execute, lambda: now)
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(turns.run_next(_BIRTH_AGENT))
        try:
            await asyncio.wait_for(running.wait(), timeout=3)
            row = await live_row()
            assert row["active_workers_count"] == 1
            assert row["subagents"] == [{**expected, "status": "running"}]
        finally:
            finish.set()
    row = await live_row()
    assert row["active_workers_count"] == 0
    assert row["subagents"] == [{**expected, "status": "idling"}]

    _ = await birth.create_child(
        parent.agent,
        SpawnAgent(
            prompt="Review changes",
            label="Review",
            operation_key="second-worker",
            model="child-model",
        ),
        nullcontext,
    )
    await _assert_parallel_worker_snapshots(activity, parent.agent)


async def _assert_parallel_worker_snapshots(activity: OperatorActivity, parent: UUID) -> None:
    gate = Lock()
    writes = activity.writes
    claimed_writes = replace(writes, node=replace(writes.node, commit_gate=gate))
    concurrent_activity = replace(activity, writes=claimed_writes)
    with gate:
        snapshots = await asyncio.wait_for(
            asyncio.gather(*(concurrent_activity.children(parent) for _ in range(4))),
            timeout=3,
        )
    assert all(
        [(child.agent, child.status) for child in snapshot]
        == [(_BIRTH_AGENT, "idling"), (_SECOND_WORKER, "idling")]
        for snapshot in snapshots
    )


def _signed_birth_scope(
    profile: ChatBirthConfig, permit: ManagedChatPermit, parents: tuple[UUID, ...]
) -> ScopedChatBirth:
    bound = permit.model_copy(
        update={"profile_sha256": managed_profile_digest(profile), "sdk_parents": parents}
    )
    payload = bound.signing_bytes()
    return ScopedChatBirth(
        profile=profile,
        permit=SignedDocument(
            payload=payload.decode(), signature=KEYS[OPERATOR].sign(payload).hex()
        ),
    )


@pytest.mark.parametrize(
    ("default", "parent_harness", "spawn", "expected"),
    [
        ("allowed", Harness.ANTIGRAVITY, SpawnAgent(model="child-model"), None),
        (
            "allowed",
            Harness.ANTIGRAVITY,
            SpawnAgent(harness=Harness.CODEX, model="gpt-6.3-astra", reasoning_effort="xhigh"),
            (Harness.CODEX, "gpt-6.3-astra", "xhigh"),
        ),
        (
            "allowed",
            Harness.CODEX,
            SpawnAgent(model="gpt-6.3-astra"),
            (Harness.CODEX, "gpt-6.3-astra", "xhigh"),
        ),
        (
            "allowed",
            Harness.CLAUDE_CODE,
            SpawnAgent(model="child-model"),
            (Harness.CLAUDE_CODE, "child-model", None),
        ),
        ("allowed", Harness.ANTIGRAVITY, SpawnAgent(model="outside-scope"), None),
        ("shared-model", Harness.ANTIGRAVITY, SpawnAgent(model="child-model"), None),
        ("absent", Harness.ANTIGRAVITY, SpawnAgent(model="child-model"), None),
        ("ungranted", Harness.CLAUDE_CODE, SpawnAgent(model="child-model"), None),
    ],
)
async def test_birth_selection_requires_the_parent_or_explicit_harness(
    tmp_path: Path,
    default: str,
    parent_harness: Harness,
    spawn: SpawnAgent,
    expected: tuple[Harness, str, str | None] | None,
) -> None:
    request, parent, original, now = _managed_worker_fixture(tmp_path)
    ((sonnet, permit),) = original.profiles
    codex = sonnet.model_copy(
        update={
            "harness": Harness.CODEX,
            "model": sonnet.model if default == "shared-model" else "gpt-6.3-astra",
            "reasoning_effort": "xhigh",
        }
    )
    parents = (parent.agent,)
    sonnet_scope = _signed_birth_scope(
        sonnet, permit, (_BIRTH_AGENT,) if default == "ungranted" else parents
    )
    profiles = [_signed_birth_scope(codex, permit, parents)]
    if default == "absent":
        profiles.append(sonnet_scope)
    if default == "ungranted":
        alternate = sonnet.model_copy(update={"model": "alternate-claude"})
        profiles.append(_signed_birth_scope(alternate, permit, parents))
    config = original.config.model_copy(
        update={
            "agents": [parent.model_copy(update={"harness": parent_harness})],
            "codex": codex.executable,
            "codex_home": codex.provider_home,
            "antigravity": codex.executable,
            "antigravity_home": codex.provider_home,
            "chat_birth": None if default == "absent" else sonnet_scope.profile,
            "chat_birth_permit": None if default == "absent" else sonnet_scope.permit,
            "chat_birth_profiles": tuple(profiles),
        }
    )
    state = prepare_managed_birth(
        config, home=request.home, uid=os.geteuid(), deployment=permit.deployment
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home)
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        provisioned.trust,
        provisioned.aliases,
        lambda: now,
        lambda: _BIRTH_AGENT,
        register,
        asyncio.Event(),
    )
    assert not birth.permits_spawn(UUID(int=5), SpawnAgent(model="child-model"))
    if expected is None:
        assert not birth.permits_spawn(parent.agent, spawn)
        with pytest.raises(ValueError, match="Select one authorized"):
            _ = await birth.create_child(parent.agent, spawn, nullcontext)
        assert not registered
        return

    assert birth.permits_spawn(parent.agent, spawn)
    _ = await birth.create_child(parent.agent, spawn, nullcontext)
    (child,) = registered
    assert (child.harness, child.model, child.reasoning_effort) == expected


@pytest.mark.parametrize("fields", [{}, {"model": None}, {"model": ""}, {"model": " \t"}])
def test_owner_spawn_request_requires_an_explicit_model(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="model"):
        _ = SpawnAgent.model_validate(fields)
