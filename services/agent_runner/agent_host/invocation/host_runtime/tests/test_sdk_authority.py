import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    AgentDirectoryRow,
    HostSDKRead,
    HostSDKRefusal,
    ReadAgentDirectory,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import TimelineHead
from base.cluster.authority.peer_contract.legacy_aliases import (
    legacy_alias_payload,
    verify_legacy_aliases,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.daemon.http_transport import RouteHandler
from base.db.sqlite.write import read_transaction
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    LegacyAliasConfig,
    NativeConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import (
    HostSteps,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.live_chat import (
    LiveChatWatch,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import provision
from services.agent_runner.agent_host.invocation.host_runtime.quiesce import (
    QuiesceGate,
    quiesce_route,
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
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    PinnedWorkspaceRead,
    read_pinned_workspace_file,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _host(home: Path, *, pending: bool = True) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    if pending:
        _ = writes.accept(
            InboundRequest(
                AGENT,
                0,
                OriginPrincipal("operator:fixture"),
                OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f01b"),
                "chat",
                "request",
            )
        )
    return writes


async def test_empty_host_turn_scan_leaves_journal_uninitialized(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve(), pending=False)

    async def unexpected(_turn: HostTurnInput) -> HostTurnResult:
        pytest.fail("an empty inbox cannot launch work")

    turns = HostTurnExecutor(writes, unexpected, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    assert turns.recover(AGENT) is None
    assert await turns.run_next(AGENT) is None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _state):
        assert (
            conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'host_turns'").fetchone() is None
        )


def test_cold_provision_preserves_committed_legacy_aliases(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    genesis = signed_membership()
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[],
        port=1,
        local_token_file=home / "not-used",
    )
    cut = "a" * 64
    for agent in (AGENT, OTHER_AGENT):
        payload = legacy_alias_payload(CLUSTER, cut, [(42, agent)])
        config.legacy_aliases = LegacyAliasConfig(
            source_sha256=cut,
            document=SignedDocument(
                payload=payload.decode(), signature=KEYS["operator"].sign(payload).hex()
            ),
        )
        if agent == AGENT:
            for _ in range(2):
                index = provision(writes, config, home=home, user_home=home).aliases
                assert index is not None and index.by_alias == {42: AGENT}
        else:
            with pytest.raises(PeerContractError, match="differ from the committed cut"):
                _ = provision(writes, config, home=home, user_home=home)
    config.legacy_aliases = None
    with pytest.raises(PeerContractError, match="cut is missing"):
        _ = provision(writes, config, home=home, user_home=home)


@pytest.mark.parametrize("state", ["local", "wrong_alias", "mixed_archive", "orphan_checkpoint"])
def test_native_original_identity_requires_its_alias_and_local_checkpoint_custody(
    tmp_path: Path, state: str
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    genesis = signed_membership()
    origin = signed_origin()
    cut = "a" * 64
    alias = 43 if state == "wrong_alias" else 42
    payload = legacy_alias_payload(CLUSTER, cut, [(alias, AGENT)])
    model_key = home / "model-key"
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[
            AgentConfig(
                agent=AGENT,
                workspace=home,
                activate=True,
                harness=Harness.MEIVA,
                model="claude-haiku-4-5-20251001",
                native=NativeConfig(thread_id=42, key_file=model_key, delivery="prefix"),
                placement=[
                    SignedDocument(
                        payload=origin.signing_bytes().decode(), signature=origin.signature.hex()
                    )
                ],
            )
        ],
        port=1,
        local_token_file=home / "not-used",
        legacy_aliases=LegacyAliasConfig(
            source_sha256=cut,
            document=SignedDocument(
                payload=payload.decode(), signature=KEYS["operator"].sign(payload).hex()
            ),
        ),
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _state):
        if state == "mixed_archive":
            _ = conn.execute("CREATE TABLE legacy_offline_scope (scope TEXT)")
        elif state == "orphan_checkpoint":
            _ = conn.execute("CREATE TABLE native_checkpoints (thread_id TEXT)")
            _ = conn.execute("INSERT INTO native_checkpoints VALUES ('42')")
    result = provision(writes, config, home=home, user_home=home)
    assert result.local_agents == ({AGENT} if state == "local" else set())


@asynccontextmanager
async def _tool_process(path: Path) -> AsyncGenerator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).with_name("sdk_tool_child.py")),
        str(path),
        str(OTHER_AGENT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={"PATH": os.defpath, "MEIVA_HOME": str(path.parent)},
    )
    try:
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        with suppress(ProcessLookupError):
            process.terminate()
        _ = await asyncio.wait_for(process.wait(), 5)


async def _request(process: asyncio.subprocess.Process, action: bytes) -> str:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(action + b"\n")
    await process.stdin.drain()
    line = await asyncio.wait_for(process.stdout.readline(), 8)
    return line.decode().strip()


async def _reject_unauthorized(process: asyncio.subprocess.Process, action: bytes) -> None:
    assert (await _request(process, action)).endswith("unauthorized")


async def test_node_python_spawn_reports_missing_model_before_connecting(tmp_path: Path) -> None:
    async with _tool_process(tmp_path / "absent.sock") as caller:
        result = await _request(caller, b"spawn-without-model")
    assert "config.llm_model must be explicitly provided" in result


async def test_live_sdk_lease_refuses_writes_after_signed_handoff_and_revokes(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        configs = HostHarnessConfig(
            Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
        )
        delivery = AgentMessageDelivery(writes)
        async with AsyncExitStack() as lifetime:
            path = host_sdk_socket_path(home, lifetime)
            sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            denied = sdk.tools(claim, replace(configs, sdk_disable=("agents.send_message",)))
            assert not denied.may_send and denied.may_identify
            with denied.register(caller.pid):
                assert await _request(caller, b"identity") == str(AGENT)
                await _reject_unauthorized(caller, b"send")
            with sdk.tools(claim, configs).register(caller.pid):
                assert await _request(caller, b"identity") == str(AGENT)
                origin = signed_origin()
                writes.observe(AGENT, (origin, signed_handoff(origin, "air")))
                assert (await _request(caller, b"send")).endswith("unavailable")
            assert (await _request(caller, b"identity")).endswith("unauthorized")
        with read_transaction(home / str(AGENT) / "agent.db", timeout_s=3) as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='agent_message_outbox'"
                ).fetchone()
                is None
            )
    finally:
        _ = processing.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await processing


async def test_workspace_reads_require_a_current_claim_and_consume_individual_permissions(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    content, supplement = b"pinned primary text", b"pinned supplement"
    _ = (home / "primary.txt").write_bytes(content)
    _ = (home / "supplement.txt").write_bytes(supplement)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        config = HostHarnessConfig(
            Harness.ANTIGRAVITY,
            home,
            {"HOME": str(home)},
            Path(sys.executable),
            home,
            antigravity_workspace_reads={
                "primary": PinnedWorkspaceRead(Path("primary.txt"), sha256(content).digest()),
                "supplement": PinnedWorkspaceRead(
                    Path("supplement.txt"), sha256(supplement).digest()
                ),
            },
        )
        async with AsyncExitStack() as lifetime:
            path = host_sdk_socket_path(home, lifetime)
            sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            tools = sdk.tools(claim, config)
            primary, secondary = tools.workspace_mcp
            assert not primary.authorize(caller.pid, str(AGENT))
            request = f"workspace primary {AGENT}".encode()
            other_read = f"workspace supplement {AGENT}".encode()
            with tools.register(caller.pid):
                await _reject_unauthorized(caller, request)
                assert primary.authorize(caller.pid, str(AGENT))
                assert not primary.authorize(caller.pid, str(AGENT))
                await _reject_unauthorized(caller, f"workspace primary {OTHER_AGENT}".encode())
                await _reject_unauthorized(caller, other_read)
                assert await _request(caller, request) == content.decode()
                await _reject_unauthorized(caller, request)
                assert secondary.authorize(caller.pid, str(AGENT))
                assert await _request(caller, other_read) == supplement.decode()
                await _reject_unauthorized(caller, other_read)
            await _reject_unauthorized(caller, request)
            with tools.register(caller.pid):
                assert not primary.authorize(caller.pid, str(AGENT))
                await _reject_unauthorized(caller, request)
    finally:
        _ = processing.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await processing


def test_workspace_read_rejects_changed_bytes_and_symlink_components(tmp_path: Path) -> None:
    directory = tmp_path / "notes"
    directory.mkdir()
    file = directory / "daily.txt"
    text = b"approved text"
    _ = file.write_bytes(text)
    digest = sha256(text).digest()
    scope = PinnedWorkspaceRead(Path("notes/daily.txt"), digest)
    assert read_pinned_workspace_file(tmp_path, scope) == text.decode()
    _ = file.write_bytes(b"changed text")
    with pytest.raises(ValueError, match="configured digest"):
        _ = read_pinned_workspace_file(tmp_path, scope)
    _ = file.write_bytes(text)
    (tmp_path / "alias").symlink_to(directory, target_is_directory=True)
    with pytest.raises(OSError):
        _ = read_pinned_workspace_file(
            tmp_path, PinnedWorkspaceRead(Path("alias/daily.txt"), digest)
        )


class _AgentDirectory:
    async def read(self, request: HostSDKRead) -> AgentDirectoryRead | HostSDKRefusal:
        assert isinstance(request, ReadAgentDirectory)
        return await self.read_collaborators(request)

    async def read_collaborators(self, request: ReadAgentDirectory) -> AgentDirectoryRead:
        assert request.limit == 1
        return AgentDirectoryRead(
            agents=(
                AgentDirectoryRow(
                    agent_id=42,
                    label="Fixture",
                    status="running",
                    spawner="user",
                    machine="mini",
                    last_active_at=datetime(2026, 12, 13, tzinfo=UTC),
                    display_to_user=True,
                ),
            ),
            next_cursor=None,
        )


async def test_ordinary_agent_sdk_reads_require_live_claim_and_respect_disabled_methods(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("fixture provider unexpectedly completed")

    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    cut = "a" * 64
    signed = legacy_alias_payload(CLUSTER, cut, [(42, AGENT)])
    aliases = verify_legacy_aliases(
        writes.read_membership_snapshot(), signed, KEYS["operator"].sign(signed), expected_cut=cut
    )
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        async with AsyncExitStack() as lifetime:
            path = host_sdk_socket_path(home, lifetime)
            sdk = HostSDKServer(
                path,
                Path(sys.executable),
                os.getpid(),
                writes,
                None,
                aliases=aliases,
                directory=_AgentDirectory(),
            )
            sdk.register_peer_calls(AgentPeerCalls(writes, turns, lambda: "fixture-nonce"))
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            await _reject_unauthorized(caller, b"list")
            await _reject_unauthorized(caller, b"status")
            configs = HostHarnessConfig(
                Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
            )
            with sdk.tools(claim, configs).register(caller.pid):
                assert await _request(caller, b"list") == "[42]"
                assert await _request(caller, b"status") == "running"
                assert await _request(caller, b"last") == "None"
            disabled = ("agents.get_last_message", "agents.interrupt")
            scoped = sdk.tools(
                claim, replace(configs, harness=Harness.ANTIGRAVITY, sdk_disable=disabled)
            )
            assert scoped.peer_tools == ("list_agents", "get_status")
            with sdk.tools(claim, replace(configs, sdk_disable=disabled)).register(caller.pid):
                assert await _request(caller, b"status") == "running"
                await _reject_unauthorized(caller, b"last")
                await _reject_unauthorized(caller, b"interrupt")
    finally:
        _ = processing.cancel()
        with suppress(asyncio.CancelledError):
            _ = await processing


@dataclass
class _Slots:
    running: dict[int, tuple[int, datetime]]

    def running_slot(self, pid: int) -> tuple[int, datetime] | None:
        return self.running.get(pid)


async def test_a_schedule_process_messages_any_agent_only_while_the_engine_runs_its_slot(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    cut = "a" * 64
    # 43 is an agent another host runs; the node outbox delivers to it there.
    signed = legacy_alias_payload(CLUSTER, cut, [(42, AGENT), (43, OTHER_AGENT)])
    aliases = verify_legacy_aliases(
        writes.read_membership_snapshot(), signed, KEYS["operator"].sign(signed), expected_cut=cut
    )
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})
    sent: list[tuple[UUID, str, str]] = []
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
            aliases=aliases,
            node_send=lambda target, key, content: sent.append((target, key, content)),
        )
        sdk.bind_schedules(slots)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        await _reject_unauthorized(caller, b"schedule-send")
        sdk.register_schedule_process(caller.pid, 3, nominal)
        await _reject_unauthorized(caller, b"schedule-send")
        # A refused call forgets the process; the engine registers it again on its next run.
        sdk.register_schedule_process(caller.pid, 3, nominal)
        slots.running[caller.pid] = (3, nominal)
        assert await _request(caller, b"schedule-send") == "accepted"
        assert await _request(caller, b"schedule-send-remote") == "accepted"
        assert [(target, content) for target, _key, content in sent] == [
            (AGENT, "tick"),
            (OTHER_AGENT, "tick"),
        ]
        assert len({key for _target, key, _content in sent}) == 2
        slots.running.clear()
        await _reject_unauthorized(caller, b"schedule-send")
        assert len(sent) == 2


async def test_live_sdk_set_steps_persists_notifies_watch_and_enforces_disable_and_handoff(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("fixture provider unexpectedly completed")

    now = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)
    turns = HostTurnExecutor(writes, execute, lambda: now)
    watch = LiveChatWatch([AGENT], "b" * 32)
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        configs = HostHarnessConfig(
            Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
        )
        steps = HostSteps(writes, lambda: now)
        async with AsyncExitStack() as lifetime:
            path = host_sdk_socket_path(home, lifetime)
            sdk = HostSDKServer(
                path,
                Path(sys.executable),
                os.getpid(),
                writes,
                None,
                question_changed=lambda a, g: watch.publish(a, g, TimelineHead()),
                steps=steps,
            )
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            disabled = sdk.tools(claim, replace(configs, sdk_disable=("ui.set_steps",)))
            assert not disabled.may_set_steps
            with disabled.register(caller.pid):
                await _reject_unauthorized(caller, b"set_steps")
            enabled = sdk.tools(claim, configs)
            assert enabled.may_set_steps
            before = await watch.wait(AGENT, 0, None)
            listening = asyncio.create_task(watch.wait(AGENT, 0, before.cursor))
            await asyncio.sleep(0)
            with enabled.register(caller.pid):
                assert await _request(caller, b"set_steps") == "1"
                page = await asyncio.wait_for(listening, timeout=1)
                assert page.events == (TimelineHead(),)
                snap = steps.read(AGENT)
                assert len(snap.steps) == 1
                assert snap.steps[0].title == "Phase 1"
                assert snap.steps[0].status == "in_progress"
                origin = signed_origin()
                writes.observe(AGENT, (origin, signed_handoff(origin, "air")))
                assert (await _request(caller, b"set_steps")).endswith("unavailable")
    finally:
        _ = processing.cancel()
        with suppress(asyncio.CancelledError):
            _ = await processing


def test_second_provision_writes_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    genesis = signed_membership()
    cut = "a" * 64
    payload = legacy_alias_payload(CLUSTER, cut, [(42, AGENT)])
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[],
        port=1,
        local_token_file=home / "not-used",
        legacy_aliases=LegacyAliasConfig(
            source_sha256=cut,
            document=SignedDocument(
                payload=payload.decode(), signature=KEYS["operator"].sign(payload).hex()
            ),
        ),
    )
    first = provision(writes, config, home=home, user_home=home)
    database = writes.node.node_database

    def snapshot() -> tuple[int, int, int]:
        wal = database.with_name(database.name + "-wal")
        stat = database.stat()
        return stat.st_mtime_ns, stat.st_size, wal.stat().st_size if wal.exists() else 0

    before = snapshot()
    second = provision(writes, config, home=home, user_home=home)
    assert snapshot() == before
    assert second.aliases is not None and second.aliases.digest == (
        first.aliases.digest if first.aliases else None
    )
    assert second.trust.revision == first.trust.revision


def _now() -> datetime:
    return datetime(2026, 12, 17, tzinfo=UTC)


async def _call(route: RouteHandler, body: dict[str, object]) -> dict[str, object]:
    status, raw, _content_type = await route(json.dumps(body).encode())
    assert status == 200
    payload = object_of(json.loads, raw)
    assert is_object_dict(payload)
    return payload


async def test_status_only_does_not_begin_quiesce() -> None:
    gate = QuiesceGate(_now)
    payload = await _call(quiesce_route(gate, lambda: 2), {"status_only": True})
    assert payload["quiescing"] is False and payload["drained"] is False
    assert payload["running_turns"] == 2 and payload["quiesce_started_at"] is None
    assert not gate.is_quiescing()


async def test_quiesce_begins_once_and_waits_for_the_running_turn() -> None:
    gate = QuiesceGate(_now)
    running = [1]
    task = asyncio.create_task(_call(quiesce_route(gate, lambda: running[0]), {"timeout_s": 5.0}))
    await asyncio.sleep(0.05)
    assert gate.is_quiescing() and not task.done()
    first = gate.begin()
    running[0] = 0
    gate.notify_turn_finished()
    payload = await asyncio.wait_for(task, 2.0)
    assert payload["quiescing"] is True and payload["drained"] is True
    assert payload["quiesce_started_at"] == first.isoformat()
    assert gate.begin() == first


async def test_quiesce_times_out_with_a_running_turn() -> None:
    gate = QuiesceGate(_now)
    payload = await _call(quiesce_route(gate, lambda: 1), {"timeout_s": 0.05})
    assert payload["drained"] is False and payload["running_turns"] == 1


async def test_quiesce_rejects_a_malformed_body() -> None:
    route = quiesce_route(QuiesceGate(_now), lambda: 0)
    assert (await route(b"[1]"))[0] == 400 and (await route(b"{"))[0] == 400
