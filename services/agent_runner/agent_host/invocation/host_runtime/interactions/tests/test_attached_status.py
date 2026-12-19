from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.inbox.host_write import PrincipalNotAuthorizedError
from base.api_contracts.live_chat import AttachedRunStatus, agent_run_status_from_attached
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest
from base.cluster.authority.tests.hosting_fixture import record_local
from base.lm.harness.antigravity.rpc import AntigravityServer
from base.lm.harness.antigravity.trajectory import AgyInterfaceError, UnknownRunStatusError
from base.paths import repo_root
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_chat import (
    attached_chat_page,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AgyProviderStatus,
    AttachedRunStatusReader,
)

_OBJ = TypeAdapter(dict[str, object])
_BINDING = "a" * 32
_CASCADE = "fixture-cascade"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(root: Path) -> HostLocalWrites:
    home = root / "node"
    agents_dir = home / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True)
    genesis = signed_membership()
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            home / "host.db",
            MembershipLog(
                CLUSTER, public_key(KEYS["operator"]), body_digest(genesis.signing_bytes())
            ),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin("mini"),))
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _install_binding_schema(writes: HostLocalWrites) -> None:
    ddl = (
        (repo_root() / "db" / "schema.sql")
        .read_text(encoding="utf-8")
        .split("-- Host-level webhook subscriptions")[0]
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for statement in ddl.split(";"):
            if statement.strip():
                _ = conn.execute(statement)


def _bind(writes: HostLocalWrites, *, record_path: Path | None = None) -> None:
    _install_binding_schema(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            (_BINDING, b"v" * 32, _CASCADE, str(record_path or "/fixture/transcript_full.jsonl")),
        )


def _install_record_free(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "CREATE TABLE host_record_free_client ("
            "singleton INTEGER PRIMARY KEY CHECK (singleton = 1)) STRICT"
        )
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")


def _payload(status: str, steps: tuple[dict[str, object], ...] = ()) -> bytes:
    return json.dumps(
        {
            "status": status,
            "numTotalSteps": len(steps),
            "trajectory": {"steps": list(steps)},
        }
    ).encode()


def _provider(
    tmp_path: Path,
    handler: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    *,
    timeout_s: float | None = None,
    max_bytes: int | None = None,
) -> tuple[AgyProviderStatus, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AgyProviderStatus(
        home_dir=tmp_path,
        environ={},
        server=AntigravityServer("app:1234", "fixture-ticket"),
        http_client=client,
    )
    if timeout_s is not None:
        provider.timeout_s = timeout_s
    if max_bytes is not None:
        provider.max_bytes = max_bytes
    return provider, client


def test_provider_default_deadline_precedes_transport_deadlines(tmp_path: Path) -> None:
    provider = AgyProviderStatus(home_dir=tmp_path, environ={})
    assert 0 < provider.timeout_s < 5


@pytest.mark.parametrize(
    ("status", "steps", "expected"),
    [
        ("CASCADE_RUN_STATUS_RUNNING", (), "running"),
        ("CASCADE_RUN_STATUS_IDLE", (), "idle"),
        (
            "CASCADE_RUN_STATUS_IDLE",
            ({"type": "CORTEX_STEP_TYPE_TOOL", "status": "CORTEX_STEP_STATUS_RUNNING"},),
            "running",
        ),
    ],
)
async def test_agy_provider_status_reads_one_trajectory(
    tmp_path: Path,
    status: str,
    steps: tuple[dict[str, object], ...],
    expected: str,
) -> None:
    reads: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/GetCascadeTrajectory")
        reads.append(str(_OBJ.validate_json(request.content)["cascadeId"]))
        return httpx.Response(200, content=_payload(status, steps))

    provider, client = _provider(tmp_path, handler)
    async with client:
        assert await provider("fixture-cascade") == expected
    assert reads == ["fixture-cascade"]


async def test_agy_provider_status_reports_unavailable_on_failed_or_timed_out_read(
    tmp_path: Path,
) -> None:
    async def failed(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ReadTimeout("fixture timeout")

    provider, client = _provider(tmp_path, failed)
    async with client:
        assert await provider("fixture-cascade") == "unavailable"

    async def slow(request: httpx.Request) -> httpx.Response:
        del request
        await asyncio.sleep(1)
        return httpx.Response(200, content=_payload("CASCADE_RUN_STATUS_RUNNING"))

    provider, client = _provider(tmp_path, slow, timeout_s=0.01)
    async with client:
        assert await provider("fixture-cascade") == "unavailable"


async def test_agy_provider_status_fails_fast_on_unknown_status(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=_payload("CASCADE_RUN_STATUS_UNKNOWN"))

    provider, client = _provider(tmp_path, handler)
    async with client:
        with pytest.raises(UnknownRunStatusError, match="unknown status") as raised:
            _ = await provider("fixture-cascade")
    assert isinstance(raised.value, AgyInterfaceError)


@pytest.mark.parametrize(
    "content",
    [
        b"{not-json",
        b'{"status":"CASCADE_RUN_STATUS_RUNNING","numTotalSteps":1,"trajectory":{}}',
        b'{"status":"CASCADE_RUN_STATUS_RUNNING","numTotalSteps":1,"trajectory":{"steps":[1]}}',
    ],
)
async def test_agy_provider_status_maps_interface_errors_to_unavailable(
    tmp_path: Path, content: bytes
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=content)

    provider, client = _provider(tmp_path, handler)
    async with client:
        assert await provider("fixture-cascade") == "unavailable"


async def test_agy_provider_status_maps_oversized_response_to_unavailable(tmp_path: Path) -> None:
    content = _payload("CASCADE_RUN_STATUS_RUNNING")

    async def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=content)

    provider, client = _provider(tmp_path, handler, max_bytes=len(content) - 1)
    async with client:
        assert await provider("fixture-cascade") == "unavailable"


async def test_agy_provider_status_caches_discovered_server_and_resets_on_failure(
    tmp_path: Path,
) -> None:
    requests: list[str] = []
    failure = False

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status = 200
        wire = b"{}"
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").splitlines()
            _method, path, _ = head[0].split()
            fields = dict(line.lower().split(": ", 1) for line in head[1:] if line)
            _ = await reader.readexactly(int(fields.get("content-length", "0")))
            method = path.rsplit("/", 1)[-1]
            requests.append(method)
            if method == "GetWorkspaceInfos":
                pass
            elif method == "GetCascadeTrajectory":
                if failure:
                    status, wire = 500, b"{}"
                else:
                    status, wire = 200, _payload("CASCADE_RUN_STATUS_RUNNING")
            else:
                status, wire = 404, b"{}"
        except (asyncio.IncompleteReadError, OSError, ValueError):
            status, wire = 400, b"{}"
        writer.write(
            f"HTTP/1.1 {status} Test\r\nContent-Length: {len(wire)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + wire
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    listener = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        address = TypeAdapter(tuple[str, int]).validate_python(listener.sockets[0].getsockname())
        _, port = address
        hub = tmp_path / ".gemini" / "antigravity" / "daemon" / "hub_fixture.json"
        hub.parent.mkdir(parents=True)
        _ = hub.write_text(json.dumps({"httpPort": port, "csrfToken": "fixture-ticket"}))
        provider = AgyProviderStatus(home_dir=tmp_path, environ={})
        assert await provider("cascade-1") == "running"
        assert await provider("cascade-2") == "running"
        assert requests.count("GetWorkspaceInfos") == 1
        assert requests.count("GetCascadeTrajectory") == 2
        failure = True
        assert await provider("cascade-3") == "unavailable"
        failure = False
        assert await provider("cascade-4") == "running"
        assert requests.count("GetWorkspaceInfos") == 2
    finally:
        listener.close()
        await listener.wait_closed()


async def test_attached_status_reader_binding_states(tmp_path: Path) -> None:
    calls: list[str] = []

    async def provider(cascade_id: str) -> AttachedRunStatus:
        calls.append(cascade_id)
        return "running"

    plain = _writes(tmp_path / "plain")
    plain_reader = AttachedRunStatusReader(plain, provider)
    assert await plain_reader.read_if_attached(AGENT) is None

    free = _writes(tmp_path / "free")
    _install_record_free(free)
    free_reader = AttachedRunStatusReader(free, provider)
    assert await free_reader.read_if_attached(AGENT) == "unavailable"

    bound = _writes(tmp_path / "bound")
    _bind(bound)
    bound_reader = AttachedRunStatusReader(bound, provider)
    assert await bound_reader.read_current(AGENT, _BINDING) == "running"
    assert await bound_reader.read_current(AGENT, "b" * 32) == "unavailable"
    assert await bound_reader.read_if_attached(AGENT) == "running"
    assert calls == [_CASCADE, _CASCADE]

    corrupt = _writes(tmp_path / "corrupt")
    _install_binding_schema(corrupt)
    corrupt_reader = AttachedRunStatusReader(corrupt, provider)
    assert await corrupt_reader.read_if_attached(AGENT) == "unavailable"
    assert await corrupt_reader.read_current(AGENT, _BINDING) == "unavailable"

    denied = _writes(tmp_path / "denied")
    _install_binding_schema(denied)
    denied_reader = AttachedRunStatusReader(denied, provider)

    def authorize(_trust: ClusterTrust, _state: AuthorityState) -> None:
        raise PrincipalNotAuthorizedError("agent:fixture")

    with pytest.raises(PrincipalNotAuthorizedError):
        _ = await denied_reader.read_if_attached(AGENT, authorize)


async def test_attached_chat_page_isolates_failing_status_read(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    row: dict[str, object] = {
        "type": "USER_INPUT",
        "status": "DONE",
        "step_index": 1,
        "content": "Native input",
        "created_at": "2026-12-19T00:00:01Z",
        "tool_calls": [],
    }
    _ = record.write_text(json.dumps(row) + "\n", encoding="utf-8")
    writes = _writes(tmp_path / "timeline")
    _bind(writes, record_path=record)

    async def failed_status(_agent: UUID, _binding: str) -> AttachedRunStatus:
        raise UnknownRunStatusError("fixture unknown status")

    payload = await attached_chat_page(
        writes,
        AGENT,
        after=None,
        limit=5,
        operator="operator",
        authorize=lambda _trust, _state: None,
        clock=lambda: datetime(2026, 12, 19, tzinfo=UTC),
        read_status=failed_status,
    )
    assert payload is not None
    page = LiveTimelinePage.model_validate_json(json.dumps(payload))
    assert page.attached_run_status == "unavailable"
    assert page.entries


def test_agent_run_status_from_attached_maps_and_rejects_unknown() -> None:
    assert agent_run_status_from_attached("running") == "running"
    assert agent_run_status_from_attached("idle") == "idling"
    assert agent_run_status_from_attached("unavailable") == "unavailable"
    with pytest.raises(ValueError, match="Unknown attached run status"):
        agent_run_status_from_attached("unknown")  # type: ignore[arg-type]
