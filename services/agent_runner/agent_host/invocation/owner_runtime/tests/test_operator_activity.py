import asyncio
import os
import sys
from contextlib import AsyncExitStack, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.owner_sdk import SpawnAgent
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import KEYS, public_key, signed_membership
from base.cluster.authority.peer_contract.trust import OPERATOR, AgentNumbering, body_digest
from base.lm.harness.session import BackgroundItem, BackgroundKind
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
    NodeConfig,
    ScopedChatBirth,
    SignedDocument,
    managed_profile_digest,
    read_config,
)
from services.agent_runner.agent_host.invocation.owner_runtime.owner_sdk import (
    OwnerSDKServer,
    owner_sdk_socket_path,
    serve_owner_sdk,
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
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig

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


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        (BackgroundKind.COMMAND, "active_shells_count"),
        (BackgroundKind.CRON, "active_schedules_count"),
        (BackgroundKind.AGENT, "active_workers_count"),
    ],
)
async def test_operator_live_agents_tracks_a_spawned_hidden_worker(
    tmp_path: Path, kind: BackgroundKind, field: str
) -> None:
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
    work: dict[UUID, tuple[BackgroundItem, ...]] = {}
    aliases = LegacyAgentAliases("a" * 64, {42: parent.agent}, {parent.agent: 42})
    activity = OperatorActivity(
        writes, roster, aliases, lambda agent, _gen: work.get(agent, ()), {}, identities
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

    with writes.node.commit_gate:
        await asyncio.wait_for(_assert_no_active_workers(relay), timeout=1)
    alias = await birth.create_child(
        parent.agent,
        SpawnAgent(
            prompt="Run checks", label="Checks", operation_key="worker", model="child-model"
        ),
        nullcontext,
    )
    running, finish = asyncio.Event(), asyncio.Event()

    async def execute(_turn: OwnerTurnInput) -> OwnerTurnResult:
        _ = running.set()
        _ = await finish.wait()
        raise OwnerTurnNotSubmittedError("End fixture turn")

    expected = {
        "active_shells_count": 0,
        "active_schedules_count": 0,
        "active_workers_count": 0,
        "agent": str(_BIRTH_AGENT),
        "alias": str(alias),
        "display_to_user": False,
        "harness": "claude_code",
        "label": "Checks",
        "last_active_at": "2026-12-13T00:00:00Z",
        "model": "child-model",
        "node": "mini",
    }
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(
            OwnerTurnExecutor(writes, execute, lambda: now).run_next(_BIRTH_AGENT)
        )
        try:
            _ = await asyncio.wait_for(running.wait(), timeout=3)
            row = await _only_live_row(relay)
            assert row["active_workers_count"] == 1
            assert row["subagents"] == [{**expected, "status": "running"}]
        finally:
            _ = finish.set()
    await _assert_no_active_workers(relay)

    work[_BIRTH_AGENT] = (BackgroundItem(kind, "Pending fixture work"),)
    row = await _only_live_row(relay)
    assert row["active_workers_count"] == 1
    assert row["subagents"] == [{**expected, "status": "idling", field: 1}]
    del work[_BIRTH_AGENT]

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
    await _assert_grandchild_activity(relay, identities, work, kind, expected)


async def _live_rows(relay: OperatorRelay) -> list[dict[str, object]]:
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    payload = TypeAdapter(dict[str, object]).validate_json(body)
    return TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])


async def _only_live_row(relay: OperatorRelay) -> dict[str, object]:
    (row,) = await _live_rows(relay)
    assert row["agent"] == str(relay.grants[0].agent)
    return row


async def _assert_no_active_workers(relay: OperatorRelay) -> None:
    row = await _only_live_row(relay)
    assert row.get("active_workers_count", 0) == 0
    assert "subagents" not in row


async def test_operator_live_agents_reports_running_and_idling_status(tmp_path: Path) -> None:
    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    _ = provision(writes, state.config, home=request.home)
    roster = {parent.agent: parent.harness}
    aliases = LegacyAgentAliases("a" * 64, {42: parent.agent}, {parent.agent: 42})
    activity = OperatorActivity(writes, roster, aliases, lambda _agent, _gen: (), {}, {})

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
    assert (await _only_live_row(relay))["status"] == "idling"
    running, finish = asyncio.Event(), asyncio.Event()

    async def execute(_turn: OwnerTurnInput) -> OwnerTurnResult:
        _ = running.set()
        _ = await finish.wait()
        raise OwnerTurnNotSubmittedError("End fixture turn")

    with writes.local_turn_transaction(parent.agent, write=True) as (conn, _):
        _ = writes.stage_inbound(
            conn,
            InboundRequest(
                parent.agent,
                0,
                OriginPrincipal(f"agent:{_BIRTH_AGENT}"),
                OperationKey("parent-active-status"),
                "chat",
                "Check live sidebar status",
            ),
            target=parent.agent,
        )
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(
            OwnerTurnExecutor(writes, execute, lambda: now).run_next(parent.agent)
        )
        try:
            _ = await asyncio.wait_for(running.wait(), timeout=3)
            assert (await _only_live_row(relay))["status"] == "running"
        finally:
            _ = finish.set()
    assert (await _only_live_row(relay))["status"] == "idling"


async def _assert_grandchild_activity(
    relay: OperatorRelay,
    identities: dict[UUID, WorkerIdentity],
    work: dict[UUID, tuple[BackgroundItem, ...]],
    kind: BackgroundKind,
    expected: dict[str, int | str | bool],
) -> None:
    identities[_SECOND_WORKER] = replace(identities[_SECOND_WORKER], parent=_BIRTH_AGENT)
    work[_SECOND_WORKER] = (BackgroundItem(kind, "Pending grandchild work"),)
    row = await _only_live_row(relay)
    assert row["active_workers_count"] == 1
    assert row["subagents"] == [{**expected, "status": "idling", "active_workers_count": 1}]

    identities[_BIRTH_AGENT] = replace(identities[_BIRTH_AGENT], display_to_user=True)
    await _assert_no_active_workers(relay)
    (grant,) = relay.grants
    visible = replace(relay, grants=(grant, grant.model_copy(update={"agent": _BIRTH_AGENT})))
    rows = {row["agent"]: row for row in await _live_rows(visible)}
    parent_row, child_row = rows[str(grant.agent)], rows[str(_BIRTH_AGENT)]
    assert parent_row["active_workers_count"] == 0
    assert "subagents" not in parent_row
    assert child_row["parent_alias"] == parent_row["alias"]
    assert child_row["active_workers_count"] == 1

    identities[_BIRTH_AGENT] = replace(
        identities[_BIRTH_AGENT], parent=_SECOND_WORKER, display_to_user=False
    )
    await asyncio.wait_for(_assert_no_active_workers(visible), timeout=3)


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
        [(item.worker.agent, item.worker.status) for item in snapshot]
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


def _birth_selection_config(
    original: ManagedBirthState, parent: AgentConfig, parent_harness: Harness, default: str
) -> tuple[NodeConfig, ManagedChatPermit]:
    ((sonnet, permit),) = original.profiles
    codex = sonnet.model_copy(
        update={
            "harness": Harness.CODEX,
            "model": sonnet.model if default == "shared-model" else "gpt-6.2-sol",
            "reasoning_effort": "high",
        }
    )
    parents = () if default == "ungranted" else (parent.agent,)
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
            "agents": [
                parent.model_copy(
                    update={
                        "harness": parent_harness,
                        "sdk_disable": ("agents.spawn",) if default == "disabled" else (),
                    }
                )
            ],
            "codex": codex.executable,
            "codex_home": codex.provider_home,
            "antigravity": codex.executable,
            "antigravity_home": codex.provider_home,
            "chat_birth": None if default == "absent" else sonnet_scope.profile,
            "chat_birth_permit": None if default == "absent" else sonnet_scope.permit,
            "chat_birth_profiles": tuple(profiles),
        }
    )
    return config, permit


@pytest.mark.parametrize(
    ("default", "parent_harness", "spawn", "expected"),
    [
        (
            "allowed",
            Harness.ANTIGRAVITY,
            SpawnAgent(model="child-model"),
            (Harness.CLAUDE_CODE, "child-model", None),
        ),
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
            (Harness.CODEX, "gpt-6.3-astra", "high"),
        ),
        (
            "allowed",
            Harness.CLAUDE_CODE,
            SpawnAgent(model="child-model"),
            (Harness.CLAUDE_CODE, "child-model", None),
        ),
        ("allowed", Harness.ANTIGRAVITY, SpawnAgent(model="outside-scope"), None),
        ("shared-model", Harness.ANTIGRAVITY, SpawnAgent(model="child-model"), None),
        (
            "absent",
            Harness.ANTIGRAVITY,
            SpawnAgent(model="child-model"),
            (Harness.CLAUDE_CODE, "child-model", None),
        ),
        (
            "ungranted",
            Harness.CLAUDE_CODE,
            SpawnAgent(model="gpt-6.3-astra", reasoning_effort="xhigh"),
            (Harness.CODEX, "gpt-6.3-astra", "xhigh"),
        ),
        ("disabled", Harness.CLAUDE_CODE, SpawnAgent(model="child-model"), None),
    ],
)
async def test_birth_selection_uses_local_templates_independently_of_parent(
    tmp_path: Path,
    default: str,
    parent_harness: Harness,
    spawn: SpawnAgent,
    expected: tuple[Harness, str, str | None] | None,
) -> None:
    request, parent, original, now = _managed_worker_fixture(tmp_path)
    config, permit = _birth_selection_config(original, parent, parent_harness, default)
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
        error = PrincipalNotAuthorizedError if default == "disabled" else ValueError
        with pytest.raises(error):
            _ = await birth.create_child(parent.agent, spawn, nullcontext)
        assert not registered
        return

    assert birth.permits_spawn(parent.agent, spawn)
    _ = await birth.create_child(parent.agent, spawn, nullcontext)
    (child,) = registered
    assert (child.harness, child.model, child.reasoning_effort) == expected
    reloaded = prepare_managed_birth(
        config, home=request.home, uid=os.geteuid(), deployment=permit.deployment
    )
    assert reloaded is not None
    assert reloaded.config.agents[-1] == child


@pytest.mark.parametrize("fields", [{}, {"model": None}, {"model": ""}, {"model": " \t"}])
def test_owner_spawn_request_requires_an_explicit_model(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="model"):
        _ = SpawnAgent.model_validate(fields)


async def _spawn_from_sdk_process(
    sdk: OwnerSDKServer, claim: OwnerTurnInput, profile: OwnerHarnessConfig
) -> int:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("sdk_tool_child.py")),
        str(sdk.path),
        str(claim.inbound.receipt.agent),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        with sdk.tools(claim, profile).register(process.pid):
            output, errors = await asyncio.wait_for(process.communicate(b"spawn-flexible\n"), 8)
        assert process.returncode == 0, errors.decode()
        return int(output)
    finally:
        if process.returncode is None:
            process.kill()
            _ = await process.wait()


async def test_live_sdk_process_spawns_new_model_without_static_parent_grant(
    tmp_path: Path,
) -> None:
    request, parent, original, now = _managed_worker_fixture(tmp_path)
    config, permit = _birth_selection_config(original, parent, Harness.CLAUDE_CODE, "ungranted")
    state = prepare_managed_birth(
        config, home=request.home, uid=os.geteuid(), deployment=permit.deployment
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home)
    _ = writes.accept(
        InboundRequest(
            parent.agent,
            0,
            OriginPrincipal("operator:fixture"),
            OperationKey("node-send-v2:92a0a926-d188-4d2e-a856-c7d492265e2b"),
            "chat",
            "Spawn",
        )
    )
    entered: asyncio.Queue[OwnerTurnInput] = asyncio.Queue()
    registered: asyncio.Queue[AgentConfig] = asyncio.Queue()
    finish = asyncio.Event()

    async def execute(claim: OwnerTurnInput) -> OwnerTurnResult:
        entered.put_nowait(claim)
        _ = await finish.wait()
        raise OwnerTurnNotSubmittedError("End fixture turn")

    service = ManagedBirthService(
        state,
        writes,
        provisioned.trust,
        provisioned.aliases,
        lambda: now,
        lambda: _BIRTH_AGENT,
        registered.put,
        asyncio.Event(),
        active=provisioned.local_agents,
    )
    turns = OwnerTurnExecutor(writes, execute, lambda: now)
    async with asyncio.TaskGroup() as tasks, AsyncExitStack() as lifetime:
        _ = tasks.create_task(turns.run_next(parent.agent))
        try:
            claim = await asyncio.wait_for(entered.get(), 3)
            (request.home / "run").mkdir()
            path = owner_sdk_socket_path(request.home, lifetime)
            sdk = OwnerSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
            sdk.register_managed_births(service)
            _ = await lifetime.enter_async_context(serve_owner_sdk(sdk, euid=os.geteuid()))
            profile = OwnerHarnessConfig(
                parent.harness,
                parent.workspace,
                {"HOME": str(request.home)},
                Path(sys.executable),
                request.home,
            )
            alias = await _spawn_from_sdk_process(sdk, claim, profile)
            child = await asyncio.wait_for(registered.get(), 3)
            assert child.managed_birth is not None and child.managed_birth.alias == alias
            assert (child.harness, child.model, child.reasoning_effort) == (
                Harness.CODEX,
                "gpt-6.3-astra",
                "xhigh",
            )
        finally:
            finish.set()
