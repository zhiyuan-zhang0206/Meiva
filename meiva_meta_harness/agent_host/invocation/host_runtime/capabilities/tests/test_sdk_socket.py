"""The socket transport of the capability service: the SDK's client and `meiva.schedules` in a
child process dial a real Unix socket whose handler is `sdk_routes.dispatch` over a real service."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import pytest

from base.api_contracts.conversation.ask import parse_ask_items
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.user_delivery import parse_set_steps
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.host.host_capability_wire import (
    CreateSchedule,
    SearchMemory,
)
from base.api_contracts.host.peer_capability import AgentMessageRow, AgentStatusRow
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from meiva.support.host_sdk import (
    HOST_SDK_REQUEST,
    AskUser,
    CloseUserQuestion,
    HostSDKClient,
    HostSDKError,
    HostSDKRefusal,
    IdentifyCaller,
    InterruptAgent,
    ModelCallRecorded,
    ReadAgentLastMessage,
    ReadAgentStatus,
    RecordModelCall,
    SendToAgent,
    SetSteps,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities import sdk_routes
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import (
    ScheduleProcessCaller,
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

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = HOST_SDK_REQUEST.validate_json(await reader.readline())
        assert sdk_routes.is_capability_request(request)
        try:
            answer = await sdk_routes.dispatch(
                host.service,
                AgentCaller(
                    GRANDCHILD,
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
    lead = chain.ancestors[0]
    assert (lead.alias, lead.label, lead.host, lead.depth) == (406, "lead", "mini", 1)
    assert set(chain.workspaces) == {lead.uuid}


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


async def test_peer_reads_refuse_schedule_processes(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    caller = ScheduleProcessCaller()
    for request in (ReadAgentStatus(target=405), ReadAgentLastMessage(target=405)):
        assert await sdk_routes.dispatch(host.service, caller, request) == HostSDKRefusal(
            reason="unauthorized"
        )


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
    (tmp_path / "allowed").mkdir()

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


async def test_an_agent_caller_cannot_send_schedule_messages(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            await asyncio.to_thread(client.send_from_schedule, 407, "tick", operation_key="k")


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
    async with _serving(tmp_path, peer=peer) as (path, _host):
        client = HostSDKClient(path)
        await asyncio.to_thread(client.send, 405, "hello", operation_key="sdk-send")
        local = await asyncio.to_thread(
            client.spawn, SpawnAgent(model="m", prompt="go", label="local-worker")
        )
        remote = await asyncio.to_thread(
            client.spawn,
            SpawnAgent(model="m", label="remote-worker", machine="air"),
        )
        interrupted = await asyncio.to_thread(
            client.interrupt, 405, "stop", operation_key="sdk-interrupt"
        )
    assert peer.delivery is not None
    assert peer.delivery.sent == [
        (GRANDCHILD, ROOT, OperationKey("sdk-send"), "hello", InboxKind.PEER, None)
    ]
    assert (local.alias, remote.alias) == (501, 601)
    assert local.agent == births.local_child
    assert births.children[0][0] == GRANDCHILD
    assert births.remote_authorized[0][0] == GRANDCHILD
    assert calls.spawned_remote[0][:2] == (GRANDCHILD, "air")
    assert interrupted is True
    assert calls.requests[-1] == (
        GRANDCHILD,
        ROOT,
        InterruptAgent(target=ROOT, message="stop", operation_key="sdk-interrupt"),
    )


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
    assert delivery.sent == [
        (GRANDCHILD, REMOTE, OperationKey("sdk-remote-send"), "hi", InboxKind.PEER, None)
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
    assert recorded.sent == [
        (GRANDCHILD, ROOT, OperationKey("sdk-delivery"), "hi", InboxKind.PEER, stored)
    ]


async def test_peer_effects_refuse_schedule_processes(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    caller = ScheduleProcessCaller()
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


async def test_a_refused_remote_birth_is_unauthorized(tmp_path: Path) -> None:
    births = RecordedBirths(
        machines={None: "mini", "air": "air"},
        authorize_remote_exception=PermissionError("remote birth refused"),
    )
    peer = RecordedPeer(
        births=births,
        delivery=RecordedDelivery(),
        calls=RecordedCalls(interrupted=True),
    )
    async with _serving(tmp_path, peer=peer) as (path, _host):
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(
                client.spawn, SpawnAgent(model="m", label="worker", machine="air")
            )


class _InternalLookupDelivery(RecordedDelivery):
    async def send(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: InboxKind,
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
    ) -> object:
        del source, target, operation_key, content, kind, payload_json, delivery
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


_CALL = CallUsage(
    call_id="understand-1",
    inbox_id=None,
    occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
    model="deepseek-flash",
    tokens_in=30,
    tokens_out=2,
    tokens_reasoning=0,
    cache_read=None,
    cache_write_5m=0,
    cache_write_1h=0,
    cache_write_30m=0,
    cost_usd=0.5,
)


async def test_a_call_reported_twice_is_booked_once_for_the_caller(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    caller = AgentCaller(ROOT, workspace=tmp_path, alias_for=ALIASES.get)
    for _ in range(2):
        answer = await sdk_routes.dispatch(host.service, caller, RecordModelCall(call=_CALL))
        assert answer == ModelCallRecorded()
    with host.writes.local_turn_transaction(ROOT, write=False) as (conn, _authority):
        booked = conn.execute(
            "SELECT call_id, model, tokens_in, cost_usd FROM host_llm_usage_ledger"
        ).fetchall()
    assert booked == [("understand-1", "deepseek-flash", 30, 0.5)]


async def test_self_rows_answer_an_agent_and_refuse_schedule_processes(
    tmp_path: Path,
) -> None:
    ask = parse_ask_items([{"title": "q"}])
    steps = parse_set_steps("g", [{"title": "t", "status": "pending"}])
    async with _serving(tmp_path / "enabled-identity") as (path, _host):
        identity = await asyncio.to_thread(HostSDKClient(path).identity)
        assert str(identity.agent) == str(GRANDCHILD)
        assert identity.workspace == tmp_path / "enabled-identity"
        assert identity.alias == 407
    host = capability_host(tmp_path / "schedule")
    caller = ScheduleProcessCaller()
    for request in (
        IdentifyCaller(),
        AskUser(body=ask, operation_key="ask-1"),
        CloseUserQuestion(id=1),
        SetSteps(goal="g", steps=steps.steps),
        RecordModelCall(call=_CALL),
    ):
        assert await sdk_routes.dispatch(host.service, caller, request) == HostSDKRefusal(
            reason="unauthorized"
        )


async def test_a_schedule_send_repeats_its_operation_key_when_the_reply_is_lost() -> None:
    requests: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        requests.append(await reader.readline())
        if len(requests) > 1:
            writer.write(b'{"result":"delivered"}\n')
            await writer.drain()
        writer.close()

    with TemporaryDirectory(prefix="meiva-cap-", dir="/tmp") as directory:
        path = Path(directory) / "host.sock"
        async with await asyncio.start_unix_server(handle, path):
            await asyncio.to_thread(
                HostSDKClient(path).send_from_schedule, 405, "tick", operation_key="one"
            )
    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert b'"operation_key":"one"' in requests[0]
