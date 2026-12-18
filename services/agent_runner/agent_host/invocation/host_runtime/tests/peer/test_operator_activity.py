import asyncio
import os
import sys
from contextlib import AsyncExitStack, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.incarnation.host_sdk import AllocateShellSession, SpawnAgent
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.signing import KEYS, signed_membership
from base.cluster.authority.peer_contract.trust import OPERATOR, AgentNumbering, body_digest
from base.cluster.authority.tests.hosting_fixture import record_local
from base.lm.harness.session import BackgroundItem, BackgroundKind
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    ManagedBirthState,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
    read_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_label import write_label
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
    OperatorActivity,
    WorkerIdentity,
    managed_worker,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_relay import (
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import (
    HostSDKServer,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig

from ..birth_fixture import birth_fixture, birth_writer, fixture_registry

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")
_SECOND_WORKER = UUID("0190a000-0000-7000-8000-000000000004")
_EXTERNAL_A = UUID("0190a000-0000-7000-8000-0000000000e1")
_EXTERNAL_B = UUID("0190a000-0000-7000-8000-0000000000e2")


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
    workspace = tmp_path / "child-workspaces"
    workspace.mkdir(mode=0o700)
    executable = Path("/usr/bin/false").resolve()
    now = datetime(2026, 12, 13, tzinfo=UTC)
    config = config.model_copy(
        update={
            "genesis_digest": genesis,
            "membership": [
                SignedDocument(
                    payload=membership.decode(), signature=KEYS[OPERATOR].sign(membership).hex()
                )
            ],
            "claude": executable,
            "codex": executable,
            "antigravity": executable,
            "workspace_root": workspace,
            "node_key_file": request.key_file,
            "enable_sdk": True,
        }
    )
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), uid=os.geteuid(), user_home=request.home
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
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    roster = {parent.agent: parent.harness}
    identities: dict[UUID, WorkerIdentity] = {}

    async def register(entry: AgentConfig) -> None:
        assert entry.managed_birth is not None
        worker = managed_worker(entry.managed_birth, entry.model)
        assert worker is not None
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent, entry.chain())
        record_local(writes.node.node_database, writes.node.local_node, entry.agent)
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

    relay = OperatorRelay(
        writes, unused, lambda: (parent.agent,), None, lambda: now, activity.read, activity.children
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

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        _ = running.set()
        _ = await finish.wait()
        raise HostTurnNotSubmittedError("End fixture turn")

    expected = {
        "active_shells_count": 0,
        "active_schedules_count": 0,
        "active_workers_count": 0,
        "agent": str(_BIRTH_AGENT),
        "alias": str(alias),
        "display_to_user": False,
        "external_id": None,
        "harness": "claude_code",
        "label": "Checks",
        "last_active_at": "2026-12-13T00:00:00Z",
        "model": "child-model",
        "node": "mini",
        "source": "platform",
        "started_at": None,
    }
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(HostTurnExecutor(writes, execute, lambda: now).run_next(_BIRTH_AGENT))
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
    assert row["agent"] == str(relay.local_agents()[0])
    return row


async def _assert_no_active_workers(relay: OperatorRelay) -> None:
    row = await _only_live_row(relay)
    assert row.get("active_workers_count", 0) == 0
    assert "subagents" not in row


async def test_operator_live_agents_reports_running_and_idling_status(tmp_path: Path) -> None:
    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    _ = provision(writes, state.config, home=request.home, user_home=request.home)
    roster = {parent.agent: parent.harness}
    aliases = LegacyAgentAliases("a" * 64, {42: parent.agent}, {parent.agent: 42})
    activity = OperatorActivity(writes, roster, aliases, lambda _agent, _gen: (), {}, {})

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = OperatorRelay(
        writes, unused, lambda: (parent.agent,), None, lambda: now, activity.read, activity.children
    )
    assert (await _only_live_row(relay))["status"] == "idling"
    running, finish = asyncio.Event(), asyncio.Event()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        _ = running.set()
        _ = await finish.wait()
        raise HostTurnNotSubmittedError("End fixture turn")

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
        _ = tasks.create_task(HostTurnExecutor(writes, execute, lambda: now).run_next(parent.agent))
        try:
            _ = await asyncio.wait_for(running.wait(), timeout=3)
            assert (await _only_live_row(relay))["status"] == "running"
        finally:
            _ = finish.set()
    assert (await _only_live_row(relay))["status"] == "idling"


async def test_live_rows_carry_the_operator_label_over_the_birth_label(tmp_path: Path) -> None:
    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    _ = provision(writes, state.config, home=request.home, user_home=request.home)
    births = {parent.agent: "Born"}.get
    activity = OperatorActivity(
        writes, {parent.agent: parent.harness}, None, lambda _a, _g: (), {}, {}, birth_labels=births
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = OperatorRelay(
        writes, unused, lambda: (parent.agent,), None, lambda: now, activity.read, activity.children
    )
    assert (await _only_live_row(relay))["label"] == "Born"
    for text, shown in (("Reviewer", "Reviewer"), ("", None)):
        with writes.local_turn_transaction(parent.agent, write=True) as (conn, _):
            _ = write_label(conn, text)
        assert (await _only_live_row(relay)).get("label") == shown


@pytest.mark.parametrize("displayed", [False, True])
async def test_a_live_row_starts_hidden_when_its_agent_was_born_hidden(
    tmp_path: Path, displayed: bool
) -> None:
    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    _ = provision(writes, state.config, home=request.home, user_home=request.home)
    activity = OperatorActivity(
        writes,
        {parent.agent: parent.harness},
        None,
        lambda _a, _g: (),
        {},
        {},
        birth_displays={parent.agent: displayed}.__getitem__,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = OperatorRelay(
        writes, unused, lambda: (parent.agent,), None, lambda: now, activity.read, activity.children
    )
    view = (await _only_live_row(relay))["chat_view"]
    assert isinstance(view, dict)
    assert view["hidden"] is not displayed


async def _assert_grandchild_activity(
    relay: OperatorRelay,
    identities: dict[UUID, WorkerIdentity],
    work: dict[UUID, tuple[BackgroundItem, ...]],
    kind: BackgroundKind,
    expected: dict[str, int | str | bool | None],
) -> None:
    identities[_SECOND_WORKER] = replace(identities[_SECOND_WORKER], parent=_BIRTH_AGENT)
    work[_SECOND_WORKER] = (BackgroundItem(kind, "Pending grandchild work"),)
    row = await _only_live_row(relay)
    assert row["active_workers_count"] == 1
    assert row["subagents"] == [{**expected, "status": "idling", "active_workers_count": 1}]

    identities[_BIRTH_AGENT] = replace(identities[_BIRTH_AGENT], display_to_user=True)
    await _assert_no_active_workers(relay)
    (parent,) = relay.local_agents()
    visible = replace(relay, local_agents=lambda: (parent, _BIRTH_AGENT))
    rows = {row["agent"]: row for row in await _live_rows(visible)}
    parent_row, child_row = rows[str(parent)], rows[str(_BIRTH_AGENT)]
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


def _birth_selection_config(
    original: ManagedBirthState,
    parent: AgentConfig,
    parent_harness: Harness,
    *,
    enable_antigravity: bool = True,
) -> NodeConfig:
    executable = Path("/usr/bin/false").resolve()
    return original.config.model_copy(
        update={
            "agents": [parent.model_copy(update={"harness": parent_harness})],
            "claude": executable,
            "codex": executable,
            "antigravity": executable if enable_antigravity else None,
        }
    )


@pytest.mark.parametrize(
    ("enable_antigravity", "parent_harness", "spawn", "expected"),
    [
        (
            True,
            Harness.ANTIGRAVITY,
            SpawnAgent(model="child-model"),
            (Harness.ANTIGRAVITY, "child-model", None),
        ),
        (
            True,
            Harness.CLAUDE_CODE,
            SpawnAgent(model="gemini-4-hydrogen"),
            (Harness.ANTIGRAVITY, "gemini-4-hydrogen", None),
        ),
        (
            True,
            Harness.ANTIGRAVITY,
            SpawnAgent(harness=Harness.CODEX, model="gpt-6.3-astra", reasoning_effort="xhigh"),
            (Harness.CODEX, "gpt-6.3-astra", "xhigh"),
        ),
        (
            True,
            Harness.CODEX,
            SpawnAgent(model="gpt-6.3-astra"),
            (Harness.CODEX, "gpt-6.3-astra", None),
        ),
        (
            True,
            Harness.CODEX,
            SpawnAgent(model="claude-sonnet-4-6"),
            (Harness.CLAUDE_CODE, "claude-sonnet-4-6", None),
        ),
        (
            True,
            Harness.CLAUDE_CODE,
            SpawnAgent(model="child-model"),
            (Harness.CLAUDE_CODE, "child-model", None),
        ),
        (
            False,
            Harness.CLAUDE_CODE,
            SpawnAgent(harness=Harness.ANTIGRAVITY, model="gemini-4-hydrogen"),
            None,
        ),
    ],
)
async def test_birth_selection_allows_all_configured_harnesses_without_permits(
    tmp_path: Path,
    enable_antigravity: bool,
    parent_harness: Harness,
    spawn: SpawnAgent,
    expected: tuple[Harness, str, str | None] | None,
) -> None:
    request, parent, original, now = _managed_worker_fixture(tmp_path)
    config = _birth_selection_config(
        original,
        parent,
        parent_harness,
        enable_antigravity=enable_antigravity,
    )
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), uid=os.geteuid(), user_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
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
        with pytest.raises(ValueError):
            _ = await birth.create_child(parent.agent, spawn, nullcontext)
        assert not registered
        return

    assert birth.permits_spawn(parent.agent, spawn)
    alias = await birth.create_child(parent.agent, spawn, nullcontext)
    assert isinstance(alias, int)
    (child,) = registered
    assert (child.harness, child.model, child.reasoning_effort) == expected

    reloaded = prepare_managed_birth(
        config, registry=fixture_registry(request.home), uid=os.geteuid(), user_home=request.home
    )
    assert reloaded is not None
    assert reloaded.config.agents[-1] == child
    assert birth.permits_spawn(child.agent, SpawnAgent(model="gemini-4-hydrogen"))


async def test_birth_supports_grandchild_external_caller_and_idempotent_operation_key(
    tmp_path: Path,
) -> None:
    request, parent, original, now = _managed_worker_fixture(tmp_path)
    config = _birth_selection_config(original, parent, Harness.CLAUDE_CODE)
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), uid=os.geteuid(), user_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    ids = iter(
        (
            _BIRTH_AGENT,
            _SECOND_WORKER,
            UUID("0190a000-0000-7000-8000-000000000005"),
            UUID("0190a000-0000-7000-8000-000000000006"),
        )
    )
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        provisioned.trust,
        provisioned.aliases,
        lambda: now,
        lambda: next(ids),
        register,
        asyncio.Event(),
    )
    _ = await birth.create_child(
        parent.agent,
        SpawnAgent(model="claude-sonnet-4-6", operation_key="child-1"),
        nullcontext,
    )
    first_entry = registered[0]
    _ = await birth.create_child(
        first_entry.agent,
        SpawnAgent(model="gemini-4-hydrogen", operation_key="grandchild-1"),
        nullcontext,
    )
    external_spawn = SpawnAgent(
        harness=Harness.CODEX, model="gpt-6.3-astra", operation_key="ext-spawn-1"
    )
    external_one = await birth.create_external_child(None, external_spawn, spawner=_EXTERNAL_A)
    external_dup = await birth.create_external_child(None, external_spawn, spawner=_EXTERNAL_A)
    external_other = await birth.create_external_child(None, external_spawn, spawner=_EXTERNAL_B)
    assert external_dup == external_one
    assert external_other[1] != external_one[1]
    assert [entry.harness for entry in registered] == [
        Harness.CLAUDE_CODE,
        Harness.ANTIGRAVITY,
        Harness.CODEX,
        Harness.CODEX,
    ]
    assert [entry.agent for entry in registered] == [
        first_entry.agent,
        registered[1].agent,
        external_one[1],
        external_other[1],
    ]
    spawned_by = [
        (facts.parent, facts.spawner)
        for entry in registered[2:]
        if (facts := entry.managed_birth) is not None
    ]
    assert spawned_by == [(None, _EXTERNAL_A), (None, _EXTERNAL_B)]
    workers = [
        managed_worker(facts, entry.model)
        for entry in registered[2:]
        if (facts := entry.managed_birth) is not None
    ]
    assert [None if worker is None else worker.parent for worker in workers] == [
        _EXTERNAL_A,
        _EXTERNAL_B,
    ]


@pytest.mark.parametrize("fields", [{}, {"model": None}, {"model": ""}, {"model": " \t"}])
def test_host_spawn_request_requires_an_explicit_model(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="model"):
        _ = SpawnAgent.model_validate(fields)


async def _spawn_from_sdk_process(
    sdk: HostSDKServer, claim: HostTurnInput, profile: HostHarnessConfig
) -> int:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).parent.parent / "sdk_tool_child.py"),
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
    config = _birth_selection_config(original, parent, Harness.CLAUDE_CODE)
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), uid=os.geteuid(), user_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    _ = writes.accept(
        InboundRequest(
            parent.agent,
            0,
            OriginPrincipal("operator:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f024"),
            "chat",
            "Spawn",
        )
    )
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()
    registered: asyncio.Queue[AgentConfig] = asyncio.Queue()
    finish = asyncio.Event()

    async def execute(claim: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(claim)
        _ = await finish.wait()
        raise HostTurnNotSubmittedError("End fixture turn")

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
    turns = HostTurnExecutor(writes, execute, lambda: now)
    async with asyncio.TaskGroup() as tasks, AsyncExitStack() as lifetime:
        _ = tasks.create_task(turns.run_next(parent.agent))
        try:
            claim = await asyncio.wait_for(entered.get(), 3)
            (request.home / "run").mkdir()
            path = host_sdk_socket_path(request.home, lifetime)
            sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
            sdk.register_managed_births(service)
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            profile = HostHarnessConfig(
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


async def test_operator_live_agents_projects_harness_subagents_and_unified_shells(
    tmp_path: Path,
) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.interactions.host_shells import (
        HostShells,
    )

    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    roster = {parent.agent: Harness.ANTIGRAVITY}
    identities: dict[UUID, WorkerIdentity] = {}
    shells = HostShells(writes, request.home, lambda: now)
    _ = shells.allocate(
        parent.agent,
        AllocateShellSession(
            label="dev-server", cwd=str(parent.workspace), ttl_seconds=120, is_background=True
        ),
        workspace=parent.workspace,
    )

    async def register(entry: AgentConfig) -> None:
        assert entry.managed_birth is not None
        worker = managed_worker(entry.managed_birth, entry.model)
        assert worker is not None
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent, entry.chain())
        record_local(writes.node.node_database, writes.node.local_node, entry.agent)
        roster[entry.agent] = entry.harness
        identities[entry.agent] = worker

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
    child_alias = await birth.create_child(
        parent.agent,
        SpawnAgent(prompt="Run checks", label="Checks", operation_key="worker", model="m"),
        nullcontext,
    )
    started_epoch = now.timestamp()
    work: dict[UUID, tuple[BackgroundItem, ...]] = {
        parent.agent: (
            BackgroundItem(
                BackgroundKind.AGENT,
                "Codebase Researcher",
                item_id="conv-abc",
                started_at=started_epoch,
                active_workers_count=2,
            ),
            BackgroundItem(
                BackgroundKind.COMMAND,
                "pnpm test --watch",
                item_id="cmd-1",
                started_at=started_epoch,
            ),
        ),
        _BIRTH_AGENT: (
            BackgroundItem(
                BackgroundKind.COMMAND,
                "pytest -n 2",
                item_id="cmd-child",
                started_at=started_epoch,
            ),
        ),
    }
    aliases = LegacyAgentAliases("a" * 64, {42: parent.agent}, {parent.agent: 42})
    activity = OperatorActivity(
        writes,
        roster,
        aliases,
        lambda agent, _gen: work.get(agent, ()),
        {},
        identities,
        shells.active_count,
        shells.active_rows,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = OperatorRelay(
        writes, unused, lambda: (parent.agent,), None, lambda: now, activity.read, activity.children
    )
    row = await _only_live_row(relay)
    _assert_unified_parent_row(row, child_alias)


def _assert_unified_parent_row(row: dict[str, object], child_alias: int) -> None:
    assert row["active_workers_count"] == 2
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["subagents"])
    assert [
        (s["source"], s["agent"], s["external_id"], s["label"], s["status"]) for s in subagents
    ] == [
        ("harness", None, "conv-abc", "Codebase Researcher", "running"),
        ("platform", str(_BIRTH_AGENT), None, "Checks", "idling"),
    ]
    assert subagents[0]["active_workers_count"] == 2
    assert (subagents[1]["alias"], subagents[1]["active_shells_count"]) == (str(child_alias), 1)

    assert row["active_shells_count"] == 2
    shell_rows = TypeAdapter(list[dict[str, object]]).validate_python(row["shells"])
    assert [(s["source"], s["task_id"], s["label"]) for s in shell_rows] == [
        ("platform", "shell:0", "dev-server"),
        ("harness", "harness:cmd-1", "pnpm test --watch"),
    ]
