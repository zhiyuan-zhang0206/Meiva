"""The socket transport of the capability service: the SDK's client and `meiva.schedules` in a
child process dial a real Unix socket whose handler is `sdk_routes.dispatch` over a real service."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from uuid import UUID

import pytest

from base.api_contracts.conversation.ask import parse_ask_items
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.user_delivery import parse_set_steps
from base.api_contracts.host.host_capability_wire import (
    BornAncestor,
    CreateSchedule,
    ManageSchedule,
    ReadBornChain,
    SearchMemory,
)
from base.api_contracts.host.peer_capability import AgentMessageRow, AgentStatusRow
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.native_process.ownership import OwnedProcess
from meiva.support.host_sdk import (
    HOST_SDK_REQUEST,
    AskUser,
    CloseUserQuestion,
    HostSDKClient,
    HostSDKError,
    HostSDKRefusal,
    HostSDKRequest,
    IdentifyCaller,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    SendToAgent,
    SetSteps,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities import sdk_routes
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    ScheduleProcessCaller,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_process import (
    ScheduleProcess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.service import (
    AgentCaller,
    MemoryAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError, OperationKey

from .service_fixture import (
    ALIASES,
    CHILD,
    GRANDCHILD,
    REMOTE,
    ROOT,
    CapabilityHost,
    RecordedBirths,
    RecordedCalls,
    RecordedDelivery,
    RecordedPeer,
    capability_host,
)

_CHILD = Path(__file__).with_name("child_schedules.py")


@asynccontextmanager
async def _serving(
    tmp_path: Path,
    *,
    disabled: tuple[str, ...] = (),
    require_active: Callable[[], None] | None = None,
    authorize_source: Callable[[Connection], None] | None = None,
    spawn_scope: Callable[[], AbstractContextManager[None]] | None = None,
    peer: RecordedPeer | None = None,
) -> AsyncGenerator[tuple[Path, CapabilityHost]]:
    memory_root = tmp_path / "memory"
    memory_root.mkdir(parents=True, exist_ok=True)
    import httpx

    from base.api_contracts.memory_search import memory_content_hash

    ci_body = "# CI\nhow the CI gate runs\n"
    _ = (memory_root / "ci.md").write_text(ci_body, encoding="utf-8")

    def mem_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/search_text":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "path": "ci.md",
                            "content_hash": memory_content_hash(ci_body),
                            "kind": "body",
                            "chunk_idx": 0,
                            "score": 0.91,
                        }
                    ],
                    "embedding_space": "test:fp",
                },
            )
        return httpx.Response(
            200,
            json={"hits": [{"path": "ci.md", "score": 0.87, "cosine": 0.91}]},
        )

    mem_transport = httpx.MockTransport(mem_handler)
    mem_client = httpx.AsyncClient(transport=mem_transport)
    host = capability_host(
        tmp_path,
        memory=MemoryAccess(memory_root, "http://127.0.0.1:19531", http_client=mem_client),
        peer=peer,
    )
    active: Callable[[], None] = (lambda: None) if require_active is None else require_active
    claim: Callable[[Connection], None] = (
        (lambda _conn: None) if authorize_source is None else authorize_source
    )
    scope: Callable[[], AbstractContextManager[None]] = (
        nullcontext if spawn_scope is None else spawn_scope
    )

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = HOST_SDK_REQUEST.validate_json(await reader.readline())
        assert sdk_routes.is_capability_request(request)
        try:
            answer = await sdk_routes.dispatch(
                host.service,
                AgentCaller(
                    GRANDCHILD,
                    lambda name: name not in disabled,
                    active,
                    claim,
                    scope,
                    workspace=tmp_path,
                    alias_for=ALIASES.get,
                ),
                request,
            )
        except PermissionError:
            answer = HostSDKRefusal(reason="unauthorized")
        except AmbiguousAgentAliasError as exc:
            answer = HostSDKRefusal(reason="ambiguous_alias", candidates=exc.candidates)
        except LookupError:
            answer = HostSDKRefusal(reason="unavailable")
        except NotCurrentHostError:
            answer = HostSDKRefusal(reason="unavailable")
        except ValueError:
            answer = HostSDKRefusal(reason="invalid_request")
        writer.write(answer.model_dump_json().encode() + b"\n")
        await writer.drain()
        writer.close()

    with TemporaryDirectory(prefix="meiva-cap-", dir="/tmp") as directory:
        path = Path(directory) / "host.sock"
        server = await asyncio.start_unix_server(handle, path)
        async with server:
            yield path, host


async def test_meiva_schedules_create_and_run_now_reach_the_host_service(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, _host):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(_CHILD),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                "PATH": os.defpath,
                "MEIVA_HOME": str(tmp_path),
                HOST_SDK_SOCKET_ENV: str(path),
            },
        )
        out, err = await asyncio.wait_for(child.communicate(), 30)
    assert child.returncode == 0, err.decode()
    answer = object_of(json.loads, out)
    assert is_object_dict(answer)
    assert answer["owner"] == 407 and answer["target"] == 407
    assert answer["status"] == "scheduled"
    assert answer["missing"] == "schedule 4242 does not exist"


async def test_the_client_searches_memory_and_reads_its_birth_chain(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, _host):
        client = HostSDKClient(path)
        request = SearchMemory(query="CI gate", k=3, purpose="search")
        hits = await asyncio.to_thread(client.search_memory, request)
        chain = await asyncio.to_thread(client.born_chain)
    assert [hit.path for hit in hits] == ["ci.md"]
    assert "how the CI gate runs" in hits[0].chunk
    assert chain[0] == BornAncestor(agent_id=406, label="lead", host="mini", depth=1)


async def test_the_socket_lists_and_reads_the_callers_schedules(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, _host):
        client = HostSDKClient(path)
        created = await asyncio.to_thread(
            client.create_schedule,
            CreateSchedule(
                name="nightly",
                trigger_kind="cron",
                message="Check CI",
                cron_expr="0 3 * * *",
            ),
        )
        schedule_id = created.id
        assert isinstance(schedule_id, int)
        listed = await asyncio.to_thread(client.read_schedules)
        detail = await asyncio.to_thread(client.read_schedule, schedule_id)
        with pytest.raises(LookupError, match="schedule 4242 does not exist"):
            _ = await asyncio.to_thread(client.read_schedule, 4242)
    assert [row.id for row in listed] == [schedule_id]
    assert detail.name == "nightly" and detail.id == schedule_id


async def test_creating_a_schedule_for_an_unknown_alias_is_refused(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(LookupError, match="an agent is not known to this host"):
            _ = await asyncio.to_thread(
                client.create_schedule,
                CreateSchedule(
                    name="missing",
                    trigger_kind="every",
                    message="m",
                    target=999,
                    interval_seconds=60,
                ),
            )


async def test_a_disabled_sdk_member_is_refused_and_the_born_chain_needs_no_grant(
    tmp_path: Path,
) -> None:
    disabled = (
        "memory.search",
        "schedules.every",
        "schedules.cancel",
        "schedules.list",
        "schedules.get",
    )
    async with _serving(tmp_path, disabled=disabled) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(
                client.search_memory, SearchMemory(query="CI", purpose="search")
            )
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(
                client.create_schedule,
                CreateSchedule(name="n", trigger_kind="every", message="m", interval_seconds=60),
            )
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.read_schedules)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.read_schedule, 1)
        assert await asyncio.to_thread(client.born_chain)


def test_each_request_names_the_sdk_member_that_grants_it() -> None:
    def grant(request: HostSDKRequest) -> str | tuple[str, ...] | None:
        for operation in OPERATIONS:
            binding = operation.sdk
            if binding is not None and binding.request is type(request):
                return binding.grant(request)
        raise AssertionError(f"no SDK binding for {type(request).__name__}")

    assert (
        grant(CreateSchedule(name="n", trigger_kind="cron", message="m", cron_expr="0 3 * * *"))
        == "schedules.cron"
    )
    assert grant(ManageSchedule(schedule_id=1, operation="run_now")) == "schedules.run_now"
    assert grant(ReadScheduleDirectory()) == "schedules.list"
    assert grant(ReadScheduleDetails(schedule_id=1)) == "schedules.get"
    assert grant(ReadAgentStatus(target=405)) == "agents.get_status"
    assert grant(ReadAgentLastMessage(target=405)) == "agents.get_last_message"
    assert grant(ReadBornChain()) is None
    assert isinstance(HostSDKRefusal(reason="schedule_not_found"), HostSDKRefusal)


async def test_the_socket_reads_peer_status_and_last_message(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, host):
        host.peer.turns.active_turns[ROOT] = "autonomous-turn"
        host.peer.turns.replies[CHILD] = "latest reply"
        client = HostSDKClient(path)
        status = await asyncio.to_thread(client.agent_status, 405)
        last = await asyncio.to_thread(client.agent_last_message, 406)
        host.peer.attached[ROOT] = "idle"
        shown_idle = await asyncio.to_thread(client.agent_status, ROOT)
    assert status == AgentStatusRow(
        uuid=str(ROOT),
        alias=405,
        label=None,
        status="running",
        working=True,
        active=True,
        liveness="working",
    )
    assert last == AgentMessageRow(uuid=str(CHILD), alias=406, label=None, text="latest reply")
    assert shown_idle.status == "idling"


async def test_peer_reads_refuse_disabled_grants_and_schedule_processes(
    tmp_path: Path,
) -> None:
    disabled = ("agents.get_status", "agents.get_last_message")
    async with _serving(tmp_path, disabled=disabled) as (path, host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.agent_status, 405)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.agent_last_message, 405)
        process = ScheduleProcess(
            OwnedProcess(pid=123, birth=1.0, starttime=7),
            3,
            datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
        )
        caller = ScheduleProcessCaller(process, process.process, lambda: None)
        for request in (ReadAgentStatus(target=405), ReadAgentLastMessage(target=405)):
            assert await sdk_routes.dispatch(host.service, caller, request) == HostSDKRefusal(
                reason="unauthorized"
            )


async def test_peer_reads_recheck_active_after_the_service_call(tmp_path: Path) -> None:
    calls = 0

    def require_active() -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise NotCurrentHostError("handoff during read")

    async with _serving(tmp_path, require_active=require_active) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unavailable"):
            _ = await asyncio.to_thread(client.agent_status, 405)
    assert calls == 2


def _read_remote_status(client: HostSDKClient) -> AgentStatusRow:
    return client.agent_status(GRANDCHILD)


def _read_remote_last_message(client: HostSDKClient) -> AgentMessageRow:
    return client.agent_last_message(GRANDCHILD)


@pytest.mark.parametrize(
    ("call", "request_type", "expected"),
    [
        (
            _read_remote_status,
            ReadAgentStatus,
            AgentStatusRow(
                uuid=str(GRANDCHILD),
                alias=407,
                label=None,
                status="running",
                working=True,
                active=True,
                liveness="working",
            ),
        ),
        (
            _read_remote_last_message,
            ReadAgentLastMessage,
            AgentMessageRow(uuid=str(GRANDCHILD), alias=407, label=None, text="remote reply"),
        ),
    ],
)
async def test_a_remote_peer_read_requires_its_live_source_claim(
    tmp_path: Path,
    call: Callable[[HostSDKClient], AgentStatusRow | AgentMessageRow],
    request_type: type[ReadAgentStatus | ReadAgentLastMessage],
    expected: AgentStatusRow | AgentMessageRow,
) -> None:
    calls = RecordedCalls(status="running", last_message="remote reply")
    peer = RecordedPeer(calls=calls)
    (tmp_path / "denied").mkdir()
    (tmp_path / "allowed").mkdir()

    def refuse(_conn: Connection) -> None:
        raise PermissionError("provider process is no longer registered")

    async with _serving(
        tmp_path / "denied", peer=RecordedPeer(calls=RecordedCalls()), authorize_source=refuse
    ) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(call, client)

    async with _serving(tmp_path / "allowed", peer=peer) as (path, _host):
        client = HostSDKClient(path)
        row = await asyncio.to_thread(call, client)
    assert row == expected
    assert peer.calls is not None
    source, target, request = peer.calls.requests[0]
    assert (source, target, type(request)) == (GRANDCHILD, GRANDCHILD, request_type)


async def test_peer_reads_refuse_unknown_and_ambiguous_aliases(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, host):
        host.agents.ambiguous.add(405)
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="ambiguous"):
            _ = await asyncio.to_thread(client.agent_status, 405)
        with pytest.raises(HostSDKError, match="unknown_alias"):
            _ = await asyncio.to_thread(client.agent_last_message, 999)
        assert (await asyncio.to_thread(client.agent_status, ROOT)).uuid == str(ROOT)


async def test_an_agent_caller_cannot_reserve_or_send_schedule_messages(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.reserve_schedule_call, 407)
        with pytest.raises(HostSDKError, match="unauthorized"):
            await asyncio.to_thread(client.send_from_schedule, 407, "tick", ordinal=1)


class _RefusingScope:
    def __enter__(self) -> None:
        raise PermissionError("fixture scope refused")

    def __exit__(self, *_exc: object) -> None:
        return None


class _RecordingScope:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def __enter__(self) -> None:
        self.events.append("entered")

    def __exit__(self, *_exc: object) -> None:
        return None


def _refusing_scope() -> _RefusingScope:
    return _RefusingScope()


type _ClientCall = Callable[[HostSDKClient], object]


async def _refused_client_call(
    tmp_path: Path,
    name: str,
    call: _ClientCall,
    *,
    authorize_source: Callable[[Connection], None] | None = None,
    spawn_scope: Callable[[], AbstractContextManager[None]] | None = None,
) -> None:
    births = RecordedBirths(machines={None: "mini", "air": "air"})
    peer = RecordedPeer(
        births=births,
        delivery=RecordedDelivery(),
        calls=RecordedCalls(interrupted=True),
    )
    async with _serving(
        tmp_path / name,
        peer=peer,
        authorize_source=authorize_source,
        spawn_scope=spawn_scope,
    ) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(call, client)


async def test_the_socket_sends_spawns_and_interrupts_through_the_capability_service(
    tmp_path: Path,
) -> None:
    births = RecordedBirths(machines={None: "mini", "air": "air"})
    calls = RecordedCalls(interrupted=True, spawn_alias=601)
    peer = RecordedPeer(
        births=births,
        delivery=RecordedDelivery(),
        calls=calls,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000900"),
    )
    claims: list[object] = []
    scopes: list[str] = []

    def claim(conn: Connection) -> None:
        claims.append(conn)

    def scope() -> AbstractContextManager[None]:
        return _RecordingScope(scopes)

    async with _serving(tmp_path, peer=peer, authorize_source=claim, spawn_scope=scope) as (
        path,
        _host,
    ):
        client = HostSDKClient(path)
        await asyncio.to_thread(client.send, 405, "hello", operation_key="sdk-send")
        local_alias = await asyncio.to_thread(
            client.spawn, SpawnAgent(model="m", prompt="go", label="local-worker")
        )
        remote_alias = await asyncio.to_thread(
            client.spawn,
            SpawnAgent(model="m", label="remote-worker", machine="air"),
        )
        interrupted = await asyncio.to_thread(
            client.interrupt, 405, "stop", operation_key="sdk-interrupt"
        )
    assert peer.delivery is not None
    assert peer.delivery.enqueued == [
        (GRANDCHILD, ROOT, OperationKey("sdk-send"), "hello", "chat", None)
    ]
    assert local_alias == 501
    assert remote_alias == 601
    assert births.children[0][0] == GRANDCHILD
    assert births.remote_authorized[0][0] == GRANDCHILD
    assert calls.spawned_remote[0][:3] == (GRANDCHILD, 407, "air")
    assert interrupted is True
    assert calls.requests[-1] == (
        GRANDCHILD,
        ROOT,
        InterruptAgent(target=ROOT, message="stop", operation_key="sdk-interrupt"),
    )
    assert len(claims) == 3
    assert scopes == ["entered", "entered"]


async def test_the_socket_sends_and_interrupts_an_unknown_remote_uuid(tmp_path: Path) -> None:
    delivery = RecordedDelivery()
    calls = RecordedCalls(interrupted=True)
    peer = RecordedPeer(delivery=delivery, calls=calls)
    async with _serving(tmp_path, peer=peer) as (path, _host):
        client = HostSDKClient(path)
        await asyncio.to_thread(client.send, REMOTE, "hi", operation_key="sdk-remote-send")
        interrupted = await asyncio.to_thread(
            client.interrupt, REMOTE, "stop", operation_key="sdk-remote-interrupt"
        )
    assert interrupted is True
    assert delivery.enqueued == [
        (GRANDCHILD, REMOTE, OperationKey("sdk-remote-send"), "hi", "chat", None)
    ]
    assert calls.requests == [
        (
            GRANDCHILD,
            REMOTE,
            InterruptAgent(target=REMOTE, message="stop", operation_key="sdk-remote-interrupt"),
        )
    ]


@pytest.mark.parametrize(
    ("delivery", "stored"),
    [
        (None, None),
        (InboxDelivery.STEER, InboxDelivery.STEER),
        (InboxDelivery.QUEUE, InboxDelivery.QUEUE),
    ],
)
async def test_the_socket_carries_send_message_delivery(
    tmp_path: Path, delivery: InboxDelivery | None, stored: InboxDelivery | None
) -> None:
    recorded = RecordedDelivery()
    async with _serving(tmp_path, peer=RecordedPeer(delivery=recorded)) as (path, _host):
        client = HostSDKClient(path)
        await asyncio.to_thread(
            client.send, 405, "hi", operation_key="sdk-delivery", delivery=delivery
        )
    assert recorded.enqueued == [
        (GRANDCHILD, ROOT, OperationKey("sdk-delivery"), "hi", "chat", stored)
    ]


async def test_peer_effects_refuse_disabled_grants_and_schedule_processes(
    tmp_path: Path,
) -> None:
    calls: tuple[tuple[str, _ClientCall], ...] = (
        ("agents.send_message", lambda client: client.send(405, "hi", operation_key="k")),
        ("agents.spawn", lambda client: client.spawn(SpawnAgent(model="m", label="worker"))),
        ("agents.interrupt", lambda client: client.interrupt(405, "stop")),
    )
    for grant, call in calls:
        async with _serving(tmp_path / grant, disabled=(grant,)) as (path, _host):
            client = HostSDKClient(path)
            with pytest.raises(HostSDKError, match="unauthorized"):
                _ = await asyncio.to_thread(call, client)
    host = capability_host(tmp_path / "schedule")
    process = ScheduleProcess(
        OwnedProcess(pid=123, birth=1.0, starttime=7),
        3,
        datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
    )
    caller = ScheduleProcessCaller(process, process.process, lambda: None)
    for request in (
        SendToAgent(target=405, operation_key="k", content="hi"),
        SpawnAgent(model="m", label="worker"),
        InterruptAgent(target=405, message="stop"),
    ):
        assert await sdk_routes.dispatch(host.service, caller, request) == HostSDKRefusal(
            reason="unauthorized"
        )


async def test_peer_effects_refuse_unknown_and_ambiguous_aliases_and_bad_machines(
    tmp_path: Path,
) -> None:
    births = RecordedBirths(machines={None: "mini"})
    peer = RecordedPeer(
        births=births,
        delivery=RecordedDelivery(),
        calls=RecordedCalls(interrupted=True),
    )
    async with _serving(tmp_path, peer=peer) as (path, host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unknown_alias"):
            _ = await asyncio.to_thread(client.send, 999, "hi", operation_key="k")
        with pytest.raises(HostSDKError, match="unknown_alias"):
            _ = await asyncio.to_thread(client.interrupt, 999, "stop")
        with pytest.raises(HostSDKError, match="invalid_request"):
            _ = await asyncio.to_thread(
                client.spawn, SpawnAgent(model="m", label="worker", machine="no-such-machine")
            )
        host.agents.ambiguous.add(405)
        with pytest.raises(HostSDKError, match="ambiguous"):
            _ = await asyncio.to_thread(client.send, 405, "hi", operation_key="k")
        with pytest.raises(HostSDKError, match="ambiguous"):
            _ = await asyncio.to_thread(client.interrupt, 405, "stop")


async def test_peer_effects_report_unavailable_without_their_service_handles(
    tmp_path: Path,
) -> None:
    births = RecordedBirths(machines={None: "mini", "air": "air"})
    async with _serving(tmp_path / "no-calls", peer=RecordedPeer(births=births)) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unavailable"):
            _ = await asyncio.to_thread(client.send, 405, "hi", operation_key="k")
        with pytest.raises(HostSDKError, match="unavailable"):
            _ = await asyncio.to_thread(
                client.spawn, SpawnAgent(model="m", label="worker", machine="air")
            )
        with pytest.raises(HostSDKError, match="unavailable"):
            _ = await asyncio.to_thread(client.interrupt, 405, "stop")
    async with _serving(tmp_path / "no-births") as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.spawn, SpawnAgent(model="m", label="worker"))


class _InternalLookupDelivery(RecordedDelivery):
    def enqueue(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "message",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
        authorize_source: Callable[[Connection], None] | None = None,
    ) -> object:
        del source, target, operation_key, content, kind, payload_json, delivery, authorize_source
        raise LookupError("internal delivery failure")


async def test_peer_effect_internal_lookup_errors_stay_unavailable(tmp_path: Path) -> None:
    calls = RecordedCalls(interrupt_exception=LookupError("internal peer failure"))
    peer = RecordedPeer(delivery=_InternalLookupDelivery(), calls=calls)
    async with _serving(tmp_path, peer=peer) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unavailable"):
            _ = await asyncio.to_thread(client.send, 405, "hi", operation_key="k")
        with pytest.raises(HostSDKError, match="unavailable"):
            _ = await asyncio.to_thread(client.interrupt, 405, "stop")


async def test_peer_effect_claims_scope_and_active_checks_gate_the_call(tmp_path: Path) -> None:
    def refuse(_conn: Connection) -> None:
        raise PermissionError("provider process is no longer registered")

    await _refused_client_call(
        tmp_path,
        "send-claim",
        lambda client: client.send(405, "hi", operation_key="k"),
        authorize_source=refuse,
    )
    await _refused_client_call(
        tmp_path,
        "interrupt-claim",
        lambda client: client.interrupt(405, "stop"),
        authorize_source=refuse,
    )
    await _refused_client_call(
        tmp_path,
        "local-scope",
        lambda client: client.spawn(SpawnAgent(model="m", label="worker")),
        spawn_scope=_refusing_scope,
    )
    await _refused_client_call(
        tmp_path,
        "remote-scope",
        lambda client: client.spawn(SpawnAgent(model="m", label="worker", machine="air")),
        spawn_scope=_refusing_scope,
    )
    births = RecordedBirths(
        machines={None: "mini", "air": "air"},
        authorize_remote_exception=PermissionError("remote birth refused"),
    )
    denied_remote = RecordedPeer(
        births=births,
        delivery=RecordedDelivery(),
        calls=RecordedCalls(interrupted=True),
    )
    async with _serving(tmp_path / "remote-denied", peer=denied_remote) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(
                client.spawn, SpawnAgent(model="m", label="worker", machine="air")
            )
    active_calls: tuple[tuple[str, _ClientCall], ...] = (
        ("send-active", lambda client: client.send(405, "hi", operation_key="k")),
        ("interrupt-active", lambda client: client.interrupt(405, "stop")),
    )

    def inactive() -> None:
        raise NotCurrentHostError("handoff during call")

    for name, call in active_calls:
        births = RecordedBirths(machines={None: "mini"})
        peer = RecordedPeer(births=births, delivery=RecordedDelivery(), calls=RecordedCalls())
        async with _serving(tmp_path / name, peer=peer, require_active=inactive) as (path, _host):
            client = HostSDKClient(path)
            with pytest.raises(HostSDKError, match="unavailable"):
                _ = await asyncio.to_thread(call, client)

    spawn_births = RecordedBirths(machines={None: "mini"})
    spawn_peer = RecordedPeer(
        births=spawn_births, delivery=RecordedDelivery(), calls=RecordedCalls()
    )
    async with _serving(
        tmp_path / "spawn-active",
        peer=spawn_peer,
        require_active=inactive,
        spawn_scope=_refusing_scope,
    ) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.spawn, SpawnAgent(model="m", label="worker"))


async def test_self_rows_enforce_agent_grants_and_refuse_schedule_processes(
    tmp_path: Path,
) -> None:
    ask = parse_ask_items([{"title": "q"}])
    steps = parse_set_steps("g", [{"title": "t", "status": "pending"}])
    calls: tuple[tuple[str, Callable[[HostSDKClient], object]], ...] = (
        ("self.AGENT_ID", lambda client: client.identity()),
        ("self.AGENT_UUID", lambda client: client.identity()),
        ("ui.ask", lambda client: client.ask(ask, operation_key="ask-1")),
        ("ui.close_question", lambda client: client.close_question(1)),
        ("ui.set_steps", lambda client: client.set_steps(steps.steps, goal=steps.goal)),
    )
    for grant, call in calls:
        async with _serving(tmp_path / grant, disabled=(grant,)) as (path, _host):
            client = HostSDKClient(path)
            with pytest.raises(HostSDKError, match="unauthorized"):
                _ = await asyncio.to_thread(call, client)
    async with _serving(tmp_path / "enabled-identity") as (path, _host):
        identity = await asyncio.to_thread(HostSDKClient(path).identity)
        assert str(identity.agent) == str(GRANDCHILD)
        assert identity.workspace == tmp_path / "enabled-identity"
        assert identity.alias == 407
    host = capability_host(tmp_path / "schedule")
    process = ScheduleProcess(
        OwnedProcess(pid=123, birth=1.0, starttime=7),
        3,
        datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
    )
    caller = ScheduleProcessCaller(process, process.process, lambda: None)
    for request in (
        IdentifyCaller(),
        AskUser(body=ask, operation_key="ask-1"),
        CloseUserQuestion(id=1),
        SetSteps(goal="g", steps=steps.steps),
    ):
        assert await sdk_routes.dispatch(host.service, caller, request) == HostSDKRefusal(
            reason="unauthorized"
        )
