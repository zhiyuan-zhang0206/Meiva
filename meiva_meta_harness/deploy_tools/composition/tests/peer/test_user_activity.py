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

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import SetChatVisibility
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva.support.host_sdk import AllocateShellSession, SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    ManagedBirthState,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import write_label
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    write_chat_view,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
    worker_identity,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
    birth_writer,
    capability_bridge,
    fixture_numbers,
    fixture_registry,
)
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering
from meiva_meta_harness.fleet.user.user_relay import UserRelay

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")
_SECOND_WORKER = UUID("0190a000-0000-7000-8000-000000000004")
_EXTERNAL_A = UUID("0190a000-0000-7000-8000-0000000000e1")
_EXTERNAL_B = UUID("0190a000-0000-7000-8000-0000000000e2")


async def _unused_user(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("Live roster must use the read-only activity path")


def _managed_worker_fixture(
    tmp_path: Path,
) -> tuple[BirthRequest, AgentConfig, ManagedBirthState, datetime]:
    request, parent = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    workspace = tmp_path / "child-workspaces"
    workspace.mkdir(mode=0o700)
    executable = Path("/usr/bin/false").resolve()
    now = datetime(2026, 12, 13, tzinfo=UTC)
    config = config.model_copy(
        update={
            "agent_numbering": AgentNumbering("a" * 64, 100, (("mini", 0),)),
            "claude": executable,
            "codex": executable,
            "antigravity": executable,
            "workspace_root": workspace,
            "enable_sdk": True,
        }
    )
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), meiva_home=request.home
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
async def test_user_live_agents_tracks_a_spawned_hidden_worker(
    tmp_path: Path, kind: BackgroundKind, field: str
) -> None:
    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    roster = {parent.agent: parent.harness}
    identities: dict[UUID, WorkerIdentity] = {}

    async def register(entry: AgentConfig) -> None:
        worker = worker_identity(entry)
        assert worker is not None
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent)
        record_local(writes.node.host_db, writes.node.local_node, entry.agent)
        roster[entry.agent] = entry.harness
        identities[entry.agent] = worker

    worker_ids = iter((_BIRTH_AGENT, _SECOND_WORKER))
    birth = ManagedBirthService(
        state,
        writes,
        numbers,
        lambda: now,
        lambda: next(worker_ids),
        register,
        asyncio.Event(),
    )
    work: dict[UUID, tuple[BackgroundItem, ...]] = {}
    turns = RecordedTurns()
    activity = UserActivity(
        writes,
        roster,
        numbers.number,
        lambda agent: work.get(agent, ()),
        {},
        identities,
        running_turn_id=turns.running_turn_id,
    )

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_user,
            local_agents=lambda: (parent.agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )

    with writes.node.commit_gate:
        await asyncio.wait_for(_assert_no_active_workers(relay), timeout=1)
    alias = await birth.create_child(
        parent.agent,
        SpawnAgent(prompt="Run checks", label="Checks", model="child-model"),
        nullcontext,
    )
    expected = {
        "active": False,
        "active_descendants_count": 0,
        "active_hidden_descendants_count": 0,
        "active_shells_count": 0,
        "active_schedules_count": 0,
        "active_workers_count": 0,
        "agent": str(_BIRTH_AGENT),
        "alias": str(alias),
        "display_to_user": False,
        "external_id": None,
        "harness": "claude_code",
        "has_live_background": False,
        "has_live_schedule": False,
        "label": "Checks",
        "last_active_at": None,
        "liveness": "idle",
        "model": "child-model",
        "node": "mini",
        "source": "platform",
        "started_at": None,
        "working": False,
    }
    turns.active_turns[_BIRTH_AGENT] = "autonomous-turn"
    row = await _only_live_row(relay)
    assert (
        row["active_workers_count"],
        row["active_descendants_count"],
        row["active_hidden_descendants_count"],
        row["active"],
        row["working"],
        row["liveness"],
    ) == (1, 1, 1, True, False, "active")
    assert row["subagents"] == [
        {**expected, "status": "running", "working": True, "active": True, "liveness": "working"}
    ]
    turns.active_turns.clear()
    await _assert_no_active_workers(relay)

    work[_BIRTH_AGENT] = (BackgroundItem(kind, "Pending fixture work"),)
    row = await _only_live_row(relay)
    expected_flag = {
        "active_shells_count": "has_live_background",
        "active_schedules_count": "has_live_schedule",
    }.get(field)
    expected_nested = 1 if field == "active_workers_count" else 0
    assert (
        row["active_workers_count"],
        row["active_descendants_count"],
        row["active_hidden_descendants_count"],
    ) == (1 + expected_nested, 1 + expected_nested, 1 + expected_nested)
    expected_child = {
        **expected,
        "status": "idling",
        "active": True,
        "liveness": "active",
        field: 1,
        "active_descendants_count": expected_nested,
        "active_hidden_descendants_count": expected_nested,
    }
    if expected_flag is not None:
        expected_child[expected_flag] = True
    assert row["subagents"] == [expected_child]
    del work[_BIRTH_AGENT]

    _ = await birth.create_child(
        parent.agent,
        SpawnAgent(
            prompt="Review changes",
            label="Review",
            model="child-model",
        ),
        nullcontext,
    )
    await _assert_parallel_worker_snapshots(activity, parent.agent)
    await _assert_grandchild_activity(relay, identities, work, kind, expected, writes)


async def _live_rows(relay: UserRelay) -> list[dict[str, object]]:
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    payload = TypeAdapter(dict[str, object]).validate_json(body)
    return TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])


async def _only_live_row(relay: UserRelay) -> dict[str, object]:
    (row,) = await _live_rows(relay)
    assert row["agent"] == str(relay.local.local_agents()[0])
    return row


async def _assert_no_active_workers(relay: UserRelay) -> None:
    row = await _only_live_row(relay)
    assert row.get("active_workers_count", 0) == 0
    assert "subagents" not in row


async def test_user_live_agents_reports_running_and_idling_status(tmp_path: Path) -> None:
    request, parent, state, _now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    roster = {parent.agent: parent.harness}
    turns = RecordedTurns()
    activity = UserActivity(
        writes,
        roster,
        numbers.number,
        lambda _agent: (),
        {},
        {},
        running_turn_id=turns.running_turn_id,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=unused,
            local_agents=lambda: (parent.agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    assert (await _only_live_row(relay))["status"] == "idling"

    turns.active_turns[parent.agent] = "autonomous-turn"
    assert (await _only_live_row(relay))["status"] == "running"
    turns.active_turns.clear()
    assert (await _only_live_row(relay))["status"] == "idling"


async def test_live_rows_carry_the_user_label_over_the_birth_label(tmp_path: Path) -> None:
    request, parent, state, _now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    births = {parent.agent: "Born"}.get
    activity = UserActivity(
        writes,
        {parent.agent: parent.harness},
        lambda _agent: None,
        lambda _a: (),
        {},
        {},
        birth_labels=births,
        running_turn_id=lambda _agent: None,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=unused,
            local_agents=lambda: (parent.agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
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
    request, parent, state, _now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    activity = UserActivity(
        writes,
        {parent.agent: parent.harness},
        lambda _agent: None,
        lambda _a: (),
        {},
        {},
        birth_displays={parent.agent: displayed}.__getitem__,
        running_turn_id=lambda _agent: None,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=unused,
            local_agents=lambda: (parent.agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    view = (await _only_live_row(relay))["chat_view"]
    assert isinstance(view, dict)
    assert view["hidden"] is not displayed


def _choose_visibility(writes: HostLocalWrites, agent: UUID, *, hidden: bool) -> None:
    command = SetChatVisibility(action="set_chat_visibility", hidden=hidden)
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = write_chat_view(conn, command, born_displayed=False)


async def _assert_visible_grandchild_split(
    relay: UserRelay,
    identities: dict[UUID, WorkerIdentity],
    writes: HostLocalWrites,
    nested: int,
) -> None:
    # The user shows the child: it gets a row of its own and leaves its parent's hidden count.
    _choose_visibility(writes, _BIRTH_AGENT, hidden=False)
    (parent,) = relay.local.local_agents()
    visible = replace(
        relay, local=replace(relay.local, local_agents=lambda: (parent, _BIRTH_AGENT))
    )
    rows = {row["agent"]: row for row in await _live_rows(visible)}
    parent_row, child_row = rows[str(parent)], rows[str(_BIRTH_AGENT)]
    assert (
        parent_row["active_workers_count"],
        parent_row["active_hidden_descendants_count"],
        parent_row["active_descendants_count"],
        parent_row["active"],
        parent_row["working"],
        parent_row["liveness"],
    ) == (0, 0, 2 + nested, True, False, "active")
    assert "subagents" not in parent_row
    assert child_row["parent"] == {"agent": parent_row["agent"], "alias": parent_row["alias"]}
    assert (
        child_row["active_workers_count"],
        child_row["active_descendants_count"],
        child_row["active_hidden_descendants_count"],
    ) == (1 + nested, 1 + nested, 1 + nested)
    _choose_visibility(writes, _BIRTH_AGENT, hidden=True)
    identities[_BIRTH_AGENT] = replace(identities[_BIRTH_AGENT], parent=_SECOND_WORKER)
    await asyncio.wait_for(_assert_no_active_workers(visible), timeout=3)


async def _assert_grandchild_activity(
    relay: UserRelay,
    identities: dict[UUID, WorkerIdentity],
    work: dict[UUID, tuple[BackgroundItem, ...]],
    kind: BackgroundKind,
    expected: dict[str, int | str | bool | None],
    writes: HostLocalWrites,
) -> None:
    identities[_SECOND_WORKER] = replace(identities[_SECOND_WORKER], parent=_BIRTH_AGENT)
    work[_SECOND_WORKER] = (BackgroundItem(kind, "Pending grandchild work"),)
    row = await _only_live_row(relay)
    nested = 1 if kind is BackgroundKind.AGENT else 0
    assert (
        row["active_workers_count"],
        row["active_descendants_count"],
        row["active_hidden_descendants_count"],
    ) == (2 + nested, 2 + nested, 2 + nested)
    assert row["subagents"] == [
        {
            **expected,
            "status": "idling",
            "active": True,
            "liveness": "active",
            "active_workers_count": 1 + nested,
            "active_descendants_count": 1 + nested,
            "active_hidden_descendants_count": 1 + nested,
        }
    ]
    await _assert_visible_grandchild_split(relay, identities, writes, nested)


async def _assert_parallel_worker_snapshots(activity: UserActivity, parent: UUID) -> None:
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
) -> HostConfig:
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
            SpawnAgent(model="child-model", label="worker"),
            (Harness.ANTIGRAVITY, "child-model", None),
        ),
        (
            True,
            Harness.CLAUDE_CODE,
            SpawnAgent(model="gemini-4-hydrogen", label="worker"),
            (Harness.ANTIGRAVITY, "gemini-4-hydrogen", None),
        ),
        (
            True,
            Harness.ANTIGRAVITY,
            SpawnAgent(
                harness=Harness.CODEX,
                model="gpt-6.3-astra",
                reasoning_effort="xhigh",
                label="worker",
            ),
            (Harness.CODEX, "gpt-6.3-astra", "xhigh"),
        ),
        (
            True,
            Harness.CODEX,
            SpawnAgent(model="gpt-6.3-astra", label="worker"),
            (Harness.CODEX, "gpt-6.3-astra", None),
        ),
        (
            True,
            Harness.CODEX,
            SpawnAgent(model="claude-sonnet-4-6", label="worker"),
            (Harness.CLAUDE_CODE, "claude-sonnet-4-6", None),
        ),
        (
            True,
            Harness.CLAUDE_CODE,
            SpawnAgent(model="child-model", label="worker"),
            (Harness.CLAUDE_CODE, "child-model", None),
        ),
        (
            False,
            Harness.CLAUDE_CODE,
            SpawnAgent(harness=Harness.ANTIGRAVITY, model="gemini-4-hydrogen", label="worker"),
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
        config, registry=fixture_registry(request.home), meiva_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        numbers,
        lambda: now,
        lambda: _BIRTH_AGENT,
        register,
        asyncio.Event(),
    )
    assert not birth.permits_spawn(UUID(int=5), SpawnAgent(model="child-model", label="worker"))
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
        config, registry=fixture_registry(request.home), meiva_home=request.home
    )
    assert reloaded is not None
    assert reloaded.config.agents[-1] == child
    assert birth.permits_spawn(child.agent, SpawnAgent(model="gemini-4-hydrogen", label="worker"))


async def test_birth_supports_grandchild_and_external_caller(
    tmp_path: Path,
) -> None:
    request, parent, original, now = _managed_worker_fixture(tmp_path)
    config = _birth_selection_config(original, parent, Harness.CLAUDE_CODE)
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), meiva_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    ids = iter(
        (
            _BIRTH_AGENT,
            _SECOND_WORKER,
            UUID("0190a000-0000-7000-8000-000000000005"),
            UUID("0190a000-0000-7000-8000-000000000006"),
            UUID("0190a000-0000-7000-8000-000000000007"),
        )
    )
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        numbers,
        lambda: now,
        lambda: next(ids),
        register,
        asyncio.Event(),
    )
    _ = await birth.create_child(
        parent.agent,
        SpawnAgent(model="claude-sonnet-4-6", label="worker"),
        nullcontext,
    )
    first_entry = registered[0]
    _ = await birth.create_child(
        first_entry.agent,
        SpawnAgent(model="gemini-4-hydrogen", label="worker"),
        nullcontext,
    )
    external_spawn = SpawnAgent(harness=Harness.CODEX, model="gpt-6.3-astra", label="worker")
    external_one = await birth.create_external_child(external_spawn, spawner=_EXTERNAL_A)
    external_dup = await birth.create_external_child(external_spawn, spawner=_EXTERNAL_A)
    external_other = await birth.create_external_child(external_spawn, spawner=_EXTERNAL_B)
    assert external_dup != external_one
    assert external_other[1] not in {external_one[1], external_dup[1]}
    assert [entry.harness for entry in registered] == [
        Harness.CLAUDE_CODE,
        Harness.ANTIGRAVITY,
        Harness.CODEX,
        Harness.CODEX,
        Harness.CODEX,
    ]
    assert [entry.agent for entry in registered] == [
        first_entry.agent,
        registered[1].agent,
        external_one[1],
        external_dup[1],
        external_other[1],
    ]
    assert [entry.parent for entry in registered[2:]] == [_EXTERNAL_A, _EXTERNAL_A, _EXTERNAL_B]


@pytest.mark.parametrize("fields", [{}, {"model": None}, {"model": ""}, {"model": " \t"}])
def test_host_spawn_request_requires_an_explicit_model(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="model"):
        _ = SpawnAgent.model_validate(fields)


async def _spawn_from_sdk_process(sdk: HostSDKServer, agent: UUID, home: Path) -> int:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(
            Path(__file__).parents[4] / "agent_host/invocation/host_runtime/tests/sdk_tool_child.py"
        ),
        str(sdk.path),
        str(agent),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        with sdk.register_harness_process(agent, home, process.pid, disabled=()):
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
        config, registry=fixture_registry(request.home), meiva_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    provisioned = provision(
        writes, state.config, numbers=numbers, home=request.home, user_home=request.home
    )
    registered: asyncio.Queue[AgentConfig] = asyncio.Queue()
    service = ManagedBirthService(
        state,
        writes,
        numbers,
        lambda: now,
        lambda: _BIRTH_AGENT,
        registered.put,
        asyncio.Event(),
        active=provisioned.local_agents,
    )
    async with AsyncExitStack() as lifetime:
        (request.home / "run").mkdir()
        path = host_sdk_socket_path(request.home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_managed_births(service)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=request.home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={parent.agent: parent.harness},
                numbers=numbers,
                turns=RecordedTurns(),
                clock=lambda: now,
                allocate_uuid=lambda: _BIRTH_AGENT,
                birth_service=service,
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        alias = await _spawn_from_sdk_process(sdk, parent.agent, request.home)
        child = await asyncio.wait_for(registered.get(), 3)
        assert numbers.number(child.agent) == alias
        assert (child.harness, child.model, child.reasoning_effort) == (
            Harness.CODEX,
            "gpt-6.3-astra",
            "xhigh",
        )


async def test_user_live_agents_projects_harness_subagents_and_unified_shells(
    tmp_path: Path,
) -> None:
    from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
        HostShells,
    )

    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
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
        worker = worker_identity(entry)
        assert worker is not None
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent)
        record_local(writes.node.host_db, writes.node.local_node, entry.agent)
        roster[entry.agent] = entry.harness
        identities[entry.agent] = worker

    birth = ManagedBirthService(
        state,
        writes,
        numbers,
        lambda: now,
        lambda: _BIRTH_AGENT,
        register,
        asyncio.Event(),
    )
    child_alias = await birth.create_child(
        parent.agent,
        SpawnAgent(prompt="Run checks", label="Checks", model="m"),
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
                active_descendants_count=2,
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
    activity = UserActivity(
        writes,
        roster,
        numbers.number,
        lambda agent: work.get(agent, ()),
        {},
        identities,
        shells.active_count,
        shells.active_rows,
        running_turn_id=lambda _agent: None,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=unused,
            local_agents=lambda: (parent.agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    row = await _only_live_row(relay)
    _assert_unified_parent_row(row, child_alias)


def _assert_unified_parent_row(row: dict[str, object], child_alias: int) -> None:
    assert row["active_workers_count"] == 4
    assert row["active_descendants_count"] == 4
    assert row["active_hidden_descendants_count"] == 4
    assert row["active"] is True
    assert row["working"] is False
    assert row["liveness"] == "active"
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["subagents"])
    assert [
        (s["source"], s["agent"], s["external_id"], s["label"], s["status"], s["liveness"])
        for s in subagents
    ] == [
        ("harness", None, "conv-abc", "Codebase Researcher", "idling", "active"),
        ("platform", str(_BIRTH_AGENT), None, "Checks", "idling", "active"),
    ]
    assert subagents[0]["active_workers_count"] == 2
    assert subagents[0]["active_descendants_count"] == 2
    assert (subagents[1]["alias"], subagents[1]["active_shells_count"]) == (str(child_alias), 1)

    assert row["active_shells_count"] == 2
    shell_rows = TypeAdapter(list[dict[str, object]]).validate_python(row["shells"])
    assert [(s["source"], s["task_id"], s["label"]) for s in shell_rows] == [
        ("platform", "shell:0", "dev-server"),
        ("harness", "harness:cmd-1", "pnpm test --watch"),
    ]


async def test_stored_bridge_background_feeds_user_activity_and_roster(tmp_path: Path) -> None:
    from base.api_contracts.external_bridge import wire
    from base.api_contracts.external_bridge.wire import BridgeBackgroundItem, BridgeBinding
    from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
        append_events,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
        AttachedRunStatusReader,
    )

    request, parent, state, now = _managed_worker_fixture(tmp_path)
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(request.home / "state", (parent.agent, 42))
    _ = provision(writes, state.config, numbers=numbers, home=request.home, user_home=request.home)
    binding = BridgeBinding(
        agent_uuid=parent.agent,
        binding_id="c" * 32,
        generation=1,
        provider="antigravity",
        native_session_id="cascade-18",
    )

    def report(seq: int, status: str, items: list[BridgeBackgroundItem]) -> None:
        payload = wire.BridgeStatus.model_validate({"status": status, "background_items": items})
        event = wire.BridgeEvent(
            binding_id=binding.binding_id,
            generation=1,
            event_id=f"status-{seq}",
            seq=seq,
            payload=payload,
        )
        with writes.local_turn_transaction(parent.agent, write=True) as (conn, _):
            _ = append_events(conn, binding, [event])

    report(
        1,
        "running",
        [
            BridgeBackgroundItem(
                kind="agent",
                description="Worker (sub-1)",
                item_id="sub-1",
                started_at=now.timestamp(),
                active_workers_count=1,
                working=False,
                has_live_schedule=True,
                active_descendants_count=1,
            ),
            BridgeBackgroundItem(
                kind="command",
                description="[daemon] http.server 8766",
                item_id="cascade-18/task-8186",
                started_at=now.timestamp(),
            ),
            BridgeBackgroundItem(
                kind="schedule",
                description="schedule */5 * * * *",
                item_id="cascade-18/task-10",
                until=now.timestamp() + 3600.0,
            ),
        ],
    )
    reader = AttachedRunStatusReader(writes, lambda _agent: binding)
    activity = UserActivity(
        writes,
        {parent.agent: Harness.ANTIGRAVITY},
        numbers.number,
        lambda agent: tuple(
            item for item in reader.background_work(agent) if item.pending_at(now.timestamp())
        ),
        {},
        {},
        running_turn_id=lambda _agent: None,
    )

    async def unused(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("Live roster must use the read-only activity path")

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=unused,
            local_agents=lambda: (parent.agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    row = await _only_live_row(relay)
    _assert_bridge_background_row(row)

    # Going unavailable clears counts and Inspector rows immediately.
    report(2, "unavailable", [])
    cleared = await _only_live_row(relay)
    assert cleared.get("active_workers_count", 0) == 0
    assert cleared.get("active_shells_count", 0) == 0
    assert "subagents" not in cleared
    assert "shells" not in cleared
    assert "active_schedules" not in cleared


def _assert_bridge_background_row(row: dict[str, object]) -> None:
    assert (
        row["active_workers_count"],
        row["active_descendants_count"],
        row["active_hidden_descendants_count"],
        row["active"],
        row["working"],
        row["liveness"],
        row["active_shells_count"],
    ) == (2, 2, 2, True, False, "active", 1)
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["subagents"])
    assert [
        (s["source"], s["external_id"], s["label"], s["status"], s["working"], s["liveness"])
        for s in subagents
    ] == [("harness", "sub-1", "Worker (sub-1)", "idling", False, "active")]
    assert subagents[0]["has_live_schedule"] is True
    assert subagents[0]["active_descendants_count"] == 1
    shells = TypeAdapter(list[dict[str, object]]).validate_python(row["shells"])
    assert [(s["source"], s["task_id"], s["label"]) for s in shells] == [
        ("harness", "harness:cascade-18-task-8186", "[daemon] http.server 8766")
    ]
    schedules = TypeAdapter(list[dict[str, object]]).validate_python(row["active_schedules"])
    assert len(schedules) == 1
    assert schedules[0]["source"] == "harness"
    assert schedules[0]["name"] == "schedule */5 * * * *"
    assert schedules[0]["next_launch_at"] is not None
