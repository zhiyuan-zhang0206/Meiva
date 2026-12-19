from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.live_chat import AttachedRunStatus
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import (
    AgyPreSubmitError,
    AntigravityServer,
    HttpAgyConversationPort,
    read_trajectory,
)
from services.external_bridge.cli import make_token_provider, read_submission_witness
from services.external_bridge.core.attached_sender import AdmissionUncertainError, AttachedSender
from services.external_bridge.core.mcp_client import McpRpcError, McpStreamableClient

_TEST_BEARER = "bridge-" + hashlib.sha256(b"bridge-client-test").hexdigest()
_OBJ = TypeAdapter(dict[str, object])


def _opt_hdr(request: httpx.Request, name: str) -> str | None:
    val = object_of(request.headers.get, name)
    return val if isinstance(val, str) else None


class _FakeSseStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


async def test_mcp_client_rpc_roundtrip_and_tool_error() -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    session_hdr_seen: list[str | None] = []
    client_hdr_seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {_TEST_BEARER}"
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        method = str(body.get("method"))
        rpc_id = body["id"]
        session_hdr_seen.append(_opt_hdr(request, "mcp-session-id"))
        client_hdr_seen.append(_opt_hdr(request, "x-meiva-agent-uuid"))
        if method == "initialize":
            calls.append((method, {}))
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc_id, "result": {"protocolVersion": "2025-03-26"}},
                headers={"Mcp-Session-Id": "mcp-sess-1"},
            )
        assert method == "tools/call"
        params = body.get("params")
        assert is_object_dict(params)
        tool_name = str(params["name"])
        args = params.get("arguments")
        arg_dict = dict(args) if is_object_dict(args) else {}
        assert "agent_alias" not in arg_dict
        calls.append((tool_name, arg_dict))
        if tool_name == "get_inbox":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps({"messages": [{"id": 7}]})}
                        ],
                        "structuredContent": {"messages": [{"id": 7, "content": "ping"}]},
                        "isError": False,
                    },
                },
            )
        if tool_name == "set_steps":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "{}"}],
                        "structuredContent": {
                            "goal": arg_dict["goal"],
                            "steps": arg_dict["steps"],
                            "max_visible_items": 6,
                        },
                        "isError": False,
                    },
                },
            )
        if tool_name == "ack_inbox":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "unknown agent"}],
                        "isError": True,
                    },
                },
            )
        raise AssertionError(f"unexpected tool {tool_name}")

    counter = 0

    def next_rpc_id() -> int:
        nonlocal counter
        counter += 1
        return counter

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            next_rpc_id=next_rpc_id,
            agent_uuid="ext-uuid-1",
        )
        init_res = await client.initialize()
        assert init_res["protocolVersion"] == "2025-03-26"
        inbox = await client.get_inbox(limit=5)
        assert inbox == [{"id": 7, "content": "ping"}]
        steps_res = await client.set_steps(
            [{"title": "Phase 1", "status": "in_progress"}], goal="Ship phase 1"
        )
        assert steps_res == {
            "goal": "Ship phase 1",
            "steps": [{"title": "Phase 1", "status": "in_progress"}],
            "max_visible_items": 6,
        }
        with pytest.raises(McpRpcError, match="unknown agent"):
            _ = await client.ack_inbox([7])

    assert session_hdr_seen[0] is None
    assert session_hdr_seen[1:] == ["mcp-sess-1"] * 3
    assert client_hdr_seen == ["ext-uuid-1"] * 4
    assert [name for name, _args in calls] == [
        "initialize",
        "get_inbox",
        "set_steps",
        "ack_inbox",
    ]
    assert calls[2][1] == {
        "caller": "ext-uuid-1",
        "goal": "Ship phase 1",
        "steps": [{"title": "Phase 1", "status": "in_progress"}],
    }


async def test_mcp_client_explicitly_names_the_caller_after_claim() -> None:
    calls: list[tuple[str, dict[str, object], str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        rpc_id = body["id"]
        params = body.get("params")
        assert is_object_dict(params)
        tool_name = str(params["name"])
        raw_args = params.get("arguments")
        args = dict(raw_args) if is_object_dict(raw_args) else {}
        calls.append((tool_name, args, _opt_hdr(request, "x-meiva-agent-uuid")))
        if tool_name == "register_agent":
            structured: dict[str, object] = {"alias": 9001, "uuid": "ext-uuid-1"}
        else:
            structured = {"ok": True}
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": "{}"}],
                    "structuredContent": structured,
                    "isError": False,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
        )
        _ = await client.register_agent("Worker Alpha")
        client.agent_uuid = "ext-uuid-1"
        _ = await client.set_label("Worker Updated")
        _ = await client.display_to_user("Done", inbox_id=5)
        _ = await client.ask([{"title": "Proceed?"}], title="Confirm", description="Check")

    assert client.agent_uuid == "ext-uuid-1"
    assert [name for name, _args, _hdr in calls] == [
        "register_agent",
        "set_label",
        "display_to_user",
        "ask",
    ]
    for name, args, hdr in calls:
        assert "agent_alias" not in args
        if name == "register_agent":
            assert hdr is None
            assert args == {"label": "Worker Alpha"}
        else:
            assert hdr == args["caller"] == "ext-uuid-1"


async def test_mcp_client_clearing_steps_omits_goal() -> None:
    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        params = body.get("params")
        assert is_object_dict(params)
        args = params.get("arguments")
        assert is_object_dict(args)
        calls.append(dict(args))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "content": [{"type": "text", "text": "{}"}],
                    "structuredContent": {
                        "goal": None,
                        "steps": [],
                        "max_visible_items": 6,
                    },
                    "isError": False,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="ext-uuid-1",
        )
        result = await client.set_steps([], goal=None)

    assert calls == [{"caller": "ext-uuid-1", "steps": []}]
    assert result == {"goal": None, "steps": [], "max_visible_items": 6}


async def test_mcp_client_sse_tracks_last_event_id_on_reconnect() -> None:
    seen_last_ids: list[str | None] = []
    seen_agent_uuids: list[str | None] = []
    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        assert request.method == "GET"
        seen_last_ids.append(_opt_hdr(request, "last-event-id"))
        seen_agent_uuids.append(_opt_hdr(request, "x-meiva-agent-uuid"))
        if attempt == 1:
            stream = _FakeSseStream(
                [
                    b'id: 10\nevent: inbox_message\ndata: {"event_type":"inbox_message"}\n\n',
                ]
            )
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        stream = _FakeSseStream(
            [
                b": keepalive\n\n",
                b'id: 11\nevent: inbox_message\ndata: {"event_type":"inbox_message","id":2}\n\n',
            ]
        )
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="ext-uuid-1",
        )
        client.session_id = "mcp-sess-2"
        first_batch = [ev async for ev in client.iter_sse_events("ext-uuid-1", last_event_id=0)]
        assert len(first_batch) == 1
        assert first_batch[0].event == "inbox_message"
        assert first_batch[0].id == 10
        assert first_batch[0].data == {"event_type": "inbox_message"}
        next_cursor = first_batch[0].id or 0
        second_batch = [
            ev async for ev in client.iter_sse_events("ext-uuid-1", last_event_id=next_cursor)
        ]
        assert len(second_batch) == 1
        assert second_batch[0].event == "inbox_message"
        assert second_batch[0].id == 11

    assert seen_last_ids == [None, "10"]
    assert seen_agent_uuids == ["ext-uuid-1", "ext-uuid-1"]


class _ClientHome:
    def __init__(self) -> None:
        self.pending = True
        self.items = [{"id": 1, "operation_id": "c" * 64, "content": "input"}]
        self.lose_ack = True
        self.ack_keys: list[object] = []
        self.sent: list[str] = []
        self.accepted: set[str] = set()
        self.status: object = None
        self.status_reported = asyncio.Event()
        self.acked = asyncio.Event()

    def wire(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-meiva-client-pairing"] == "test-pairing"
        if req.method == "GET":
            assert req.url.params["binding_id"] == "a" * 32
            return httpx.Response(
                200,
                stream=_FakeSseStream(
                    [b": subscribed\n\n", b'data: {"event_type":"inbox_hint"}\n']
                ),
            )
        call = _OBJ.validate_json(req.content)
        params = _OBJ.validate_python(call["params"])
        args = _OBJ.validate_python(params["arguments"])
        assert args["binding_id"] == "a" * 32 and args["cascade_id"] == "cascade"
        result: dict[str, object]
        if params["name"] == "get_inbox":
            assert args["after_id"] == 0
            result = {"messages": self.items if self.pending else []}
        elif params["name"] == "report_runtime_state":
            assert args["caller"] == "fixture-agent"
            self.status = args["status"]
            self.status_reported.set()
            result = {"agent_uuid": "fixture-agent"}
        else:
            assert params["name"] == "ack_inbox"
            assert args["inbox_ids"] == [1]
            self.ack_keys.append(args["native_key"])
            already = not self.pending
            self.pending = False
            if self.lose_ack:
                self.lose_ack = False
                raise httpx.ReadError("ACK committed before the response was lost")
            self.acked.set()
            result = {"acked": int(not already), "already_acked": already}
        return httpx.Response(200, json={"result": {"structuredContent": result}})

    async def send(self, text: str, key: str) -> None:
        assert text == "input"
        self.sent.append(key)
        raise httpx.ReadError("App response lost")

    async def witnessed(self, key: str, _anchor: int) -> bool:
        return key in self.accepted


async def test_attached_sender_reconciles_without_resend_and_proves_zero_ack(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        slot = tmp_path / "send-slot.json"
        lock = tmp_path / "app.lock"
        sender = AttachedSender(mcp, slot, lock, home.send, home.witnessed, _same_endpoint, _anchor)
        with pytest.raises(AdmissionUncertainError):
            await sender.sweep()
        assert home.pending and slot.exists()
        key, retry = home.sent
        assert key == retry
        home.accepted.add(key)
        with pytest.raises(httpx.ReadError):
            await sender.sweep()
        assert not home.pending and slot.exists()
        restarted = AttachedSender(
            mcp, slot, lock, home.send, home.witnessed, _same_endpoint, _anchor
        )
        await restarted.sweep()
        assert home.sent == [key, key]
        assert not slot.exists()
        (ready,) = [event async for event in mcp.iter_sse_events("fixture-agent")]
        assert ready.event == "keepalive"
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(restarted.run(read_status=_running))
            _ = await asyncio.wait_for(home.status_reported.wait(), 5)
            assert home.status == "running"
            _ = task.cancel()


async def _same_endpoint() -> None:
    return None


async def _anchor() -> int:
    return 0


async def _running() -> AttachedRunStatus:
    return "running"


@pytest.mark.parametrize("failure", ["outer-json", "inner-json", "read-timeout", "read-bug"])
async def test_advisory_status_failure_does_not_cancel_inbox_send(
    tmp_path: Path, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    home = _ClientHome()
    home.lose_ack = False
    sending = asyncio.Event()
    private_response = "Sensitive app response fixture"

    def wire(request: httpx.Request) -> httpx.Response:
        if b'"report_runtime_state"' not in request.content or failure.startswith("read-"):
            return home.wire(request)
        home.status_reported.set()
        if failure == "inner-json":
            return httpx.Response(200, json={"result": {"content": [{"text": "{broken"}]}})
        return httpx.Response(200, content=b"{broken")

    async def send(_text: str, key: str) -> None:
        sending.set()
        _ = await home.status_reported.wait()
        await asyncio.sleep(0)
        home.accepted.add(key)

    async def read_status() -> AttachedRunStatus:
        _ = await sending.wait()
        if failure == "read-timeout":
            async with asyncio.timeout(0):
                await asyncio.sleep(0)
        if failure == "read-bug":
            raise LookupError(private_response)
        return "running"

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        mcp = McpStreamableClient(
            "https://meiva.example/mcp",
            lambda: _TEST_BEARER,
            http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        slot = tmp_path / "send-slot.json"
        sender = AttachedSender(
            mcp, slot, tmp_path / "app.lock", send, home.witnessed, _same_endpoint, _anchor
        )
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(sender.run(read_status=read_status))
            _ = await asyncio.wait_for(home.acked.wait(), 5)
            _ = task.cancel()
    assert not slot.exists()
    assert home.ack_keys == list(home.accepted)
    if failure.startswith("read-"):
        assert home.status == "unavailable"
    if failure == "read-bug":
        assert "LookupError" in caplog.text
        assert private_response not in caplog.text


async def test_empty_status_token_does_not_cancel_inbox_send(tmp_path: Path) -> None:
    home = _ClientHome()
    home.lose_ack = False
    started = asyncio.Event()
    status_failed = asyncio.Event()
    bearer_file = tmp_path / "bearer"
    _ = bearer_file.write_text(_TEST_BEARER)
    read_token = make_token_provider(bearer_file, None, {})

    def token_provider() -> str:
        try:
            return read_token()
        except ValueError:
            status_failed.set()
            raise

    async def send(_text: str, key: str) -> None:
        started.set()
        _ = await status_failed.wait()
        _ = bearer_file.write_text(_TEST_BEARER)
        home.accepted.add(key)

    async def read_status() -> AttachedRunStatus:
        _ = await started.wait()
        _ = bearer_file.write_text("")
        return "running"

    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            "https://meiva.example/mcp",
            token_provider,
            http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        slot = tmp_path / "send-slot.json"
        sender = AttachedSender(
            mcp, slot, tmp_path / "app.lock", send, home.witnessed, _same_endpoint, _anchor
        )
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(sender.run(read_status=read_status))
            _ = await asyncio.wait_for(home.acked.wait(), 5)
            _ = task.cancel()
    assert not slot.exists()
    assert len(home.ack_keys) == 1 and home.ack_keys == list(home.accepted)


@pytest.mark.parametrize("failure", [AgyPreSubmitError, httpx.ConnectError])
async def test_healthy_restart_sends_head_after_two_pre_submit_failures(
    tmp_path: Path, failure: type[Exception]
) -> None:
    home = _ClientHome()
    home.lose_ack = False
    attempted: list[str] = []
    recovered: list[str] = []
    discovery = 0

    async def fail_send(_text: str, key: str) -> None:
        attempted.append(key)
        raise failure("Test connection refused before the app write")

    async def healthy_send(_text: str, key: str) -> None:
        recovered.append(key)
        home.accepted.add(key)

    async def rediscover() -> None:
        nonlocal discovery
        discovery += 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            "https://meiva.example/mcp",
            lambda: _TEST_BEARER,
            http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        path = tmp_path / "slot.json"
        lock = tmp_path / "lock"
        sender = AttachedSender(mcp, path, lock, fail_send, home.witnessed, rediscover, _anchor)
        with pytest.RaisesGroup(pytest.RaisesExc(AdmissionUncertainError, match="wake exhausted")):
            await asyncio.wait_for(sender.run(read_status=_running), 4)
        first, second = attempted
        assert first == second
        assert discovery == 1
        assert not path.exists() and not home.ack_keys and home.pending

        restarted = AttachedSender(
            mcp, path, lock, healthy_send, home.witnessed, rediscover, _anchor
        )
        await restarted.sweep()
    assert recovered == [first]
    assert home.ack_keys == [first]
    assert not path.exists()


async def test_witness_reads_only_the_submission_range_of_a_long_session() -> None:
    count, anchor = 6_300, 6_299
    steps = [
        {"userInput": {"clientMessageId": f"item-{idx}", "items": [{"text": "x" * 3_800}]}}
        for idx in range(count)
    ]
    full_wire = json.dumps({"trajectory": {"steps": steps}, "numTotalSteps": count}).encode()
    tail_wire = json.dumps({"steps": steps[anchor:]}).encode()
    metadata_wire = json.dumps({"trajectoryId": "fixture-trajectory", "numSteps": count}).encode()
    reads: list[int] = []

    def wire(request: httpx.Request) -> httpx.Response:
        args = _OBJ.validate_json(request.content)
        if request.url.path.endswith("/GetConversationMetadata"):
            assert args == {"conversationId": "cascade"}
            reads.append(len(metadata_wire))
            return httpx.Response(200, content=metadata_wire)
        assert request.url.path.endswith("/GetCascadeTrajectorySteps")
        assert args == {
            "cascadeId": "cascade",
            "stepOffset": anchor,
            "trajectoryVerbosity": "CLIENT_TRAJECTORY_VERBOSITY_FULL",
            "disableRehydration": True,
        }
        reads.append(len(tail_wire))
        return httpx.Response(200, content=tail_wire)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        assert await read_submission_witness(
            AntigravityServer("127.0.0.1:8200", "fixture-ticket"),
            "cascade",
            f"item-{count - 1}",
            anchor,
            http,
        )
    assert reads == [len(metadata_wire), len(tail_wire)]
    assert len(full_wire) > 24_000_000 and sum(reads) < 4_000


@pytest.mark.parametrize(
    ("metadata", "response", "expected"),
    [
        ({"trajectoryId": "fixture"}, {}, None),
        ({"trajectoryId": "fixture", "numSteps": 0}, {}, None),
        ({"trajectoryId": "fixture", "numSteps": 0}, {"steps": []}, False),
    ],
    ids=["no-count", "no-steps", "explicit-empty"],
)
async def test_witness_requires_explicit_step_count_and_steps(
    metadata: dict[str, object], response: dict[str, object], expected: bool | None
) -> None:
    def wire(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetConversationMetadata"):
            return httpx.Response(200, json=metadata)
        assert request.url.path.endswith("/GetCascadeTrajectorySteps")
        return httpx.Response(200, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        assert (
            await read_submission_witness(
                AntigravityServer("127.0.0.1:8200", "fixture-ticket"), "cascade", "id", 0, http
            )
            is expected
        )


class _DelayedAdmission:
    def __init__(self, *, reveal: bool) -> None:
        self.reveal = reveal
        self.sent: list[str] = []
        self.samples = 0
        self.visible_at = 0.0

    def wire(self, request: httpx.Request) -> httpx.Response:
        payload = _OBJ.validate_json(request.content)
        assert payload["cascadeId"] == "cascade"
        now = asyncio.get_running_loop().time()
        if request.url.path.endswith("/SendUserCascadeMessage"):
            key = payload["clientMessageId"]
            assert isinstance(key, str)
            self.sent.append(key)
            self.visible_at = now + 0.1
            return httpx.Response(200, json={})
        assert request.url.path.endswith("/GetCascadeTrajectory")
        self.samples += 1
        visible = self.reveal and self.samples > 1 and now >= self.visible_at
        steps = [{"userInput": {"clientMessageId": self.sent[0]}}] if visible else []
        return httpx.Response(
            200,
            json={"status": "CASCADE_RUN_STATUS_RUNNING", "trajectory": {"steps": steps}},
        )


@pytest.mark.parametrize("reveal", [True, False], ids=["late-witness", "missing-witness"])
async def test_attached_sender_waits_for_admission_after_app_success(
    tmp_path: Path, reveal: bool, caplog: pytest.LogCaptureFixture
) -> None:
    home = _ClientHome()
    home.lose_ack = False
    if not reveal:
        home.items.append({"id": 2, "operation_id": "d" * 64, "content": "next input"})
    app = _DelayedAdmission(reveal=reveal)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http,
        httpx.AsyncClient(transport=httpx.MockTransport(app.wire)) as connect,
    ):
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        port = HttpAgyConversationPort.from_endpoint(
            ls_address="127.0.0.1:8101", http_client=connect
        )
        server = port.server
        assert server is not None

        async def send(text: str, key: str) -> object:
            return await port.send_user_message("cascade", text, client_message_id=key)

        async def witnessed(key: str, _anchor: int) -> bool:
            trajectory = await read_trajectory(server, "cascade", client=connect)
            return trajectory.client_message_ids().count(key) == 1

        slot = tmp_path / "send-slot.json"
        sender = AttachedSender(
            mcp,
            slot,
            tmp_path / "app.lock",
            send,
            witnessed,
            _same_endpoint,
            _anchor,
            admission_wait_s=2.5,
        )
        if reveal:
            await sender.sweep()
            await sender.sweep()
        else:
            with pytest.RaisesGroup(pytest.RaisesExc(AdmissionUncertainError, match="unconfirmed")):
                await asyncio.wait_for(sender.run(read_status=_running), timeout=5)
    (key,) = app.sent
    assert app.samples >= 2
    assert caplog.text.count(f"Submitting slot {slot} stalled for inbox ID 1.") == int(not reveal)
    if reveal:
        assert home.ack_keys == [key]
        assert not slot.exists()
    else:
        assert not home.ack_keys
        saved = _OBJ.validate_json(slot.read_bytes())
        assert (saved["phase"], saved["native_key"], saved["inbox_id"]) == ("submitting", key, 1)
        assert "stop the bridge, remove this slot file, then restart" in caplog.text
