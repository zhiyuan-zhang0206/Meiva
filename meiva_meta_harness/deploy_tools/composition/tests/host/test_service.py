from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.clock import SYSTEM_TIMERS
from base.db.sqlite.schema import ensure_database
from base.host.env.processes import ProcessHomes
from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import (
    HostScheduleEntry,
    HostSchedulePeerEnvelope,
    HostSchedulePeerRequest,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    entry_of,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.engine import (
    HostScheduleEngine,
    ScriptLaunch,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.service import HostSchedulesService
from meiva_meta_harness.agent_host.invocation.host_schedules.store import NewSchedule, ScheduleRow
from meiva_meta_harness.browser_http.contracts.schedules import (
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.schedules import (
    FleetScheduleOwnershipError,
    PeerSchedulesSnapshot,
    assert_single_owner_schedules,
    bind_schedule_peers,
    detect_single_owner_schedule_conflicts,
)
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.storage.schemas.host import HOST_DB

_OWNER = UUID("01936f7e-0000-7000-8000-000000000001")
_NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600)


@dataclass
class _Databases:
    root: Path

    @contextmanager
    def _open(self, path: Path) -> Generator[sqlite3.Connection]:
        with closing(sqlite3.connect(path, autocommit=True)) as conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            yield conn
            _ = conn.execute("COMMIT")

    def host_transaction(self, *, write: bool) -> AbstractContextManager[sqlite3.Connection]:
        del write
        return self._open(self.root / "host.db")

    def agent_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[sqlite3.Connection]:
        del write
        return self._open(self.root / f"{agent}.db")

    def active_agents(self) -> Iterable[UUID]:
        return (_OWNER,)


@dataclass
class _Sink:
    sent: list[tuple[UUID, str]] = field(default_factory=list[tuple[UUID, str]])

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        del owner, key
        self.sent.append((target, content))

    def from_node(self, target: UUID, key: str, content: str) -> None:
        del key
        self.sent.append((target, content))


@pytest.fixture
def service(tmp_path: Path) -> HostSchedulesService:
    ensure_database(tmp_path / "host.db", HOST_DB, darwin=False, timeout_s=0)
    engine = HostScheduleEngine(
        _Databases(tmp_path),
        _Sink(),
        ScriptLaunch(
            interpreter=Path(sys.executable),
            environ={"PATH": "/usr/bin:/bin"},
            work_root=tmp_path / "work",
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            node="mini",
            sdk_socket=tmp_path / "schedule.sock",
        ),
        lambda: _NOW,
        timers=SYSTEM_TIMERS,
    )
    _ = engine.create(
        None,
        NewSchedule(
            name="report",
            description=None,
            trigger=_EVERY,
            action="script",
            timeout_seconds=30,
            next_fire_at=_NOW + timedelta(hours=1),
            created_by=None,
            script_text="print('report-ran')",
        ),
    )
    return HostSchedulesService(
        node="mini",
        known_hosts=frozenset({"mini", "air"}),
        clock=lambda: _NOW,
        engine=engine,
        agent_state_dir=tmp_path,
        work_root=tmp_path / "work",
        agents=lambda: (),
        agent_alias=lambda _agent: None,
    )


def _row(*, enabled: bool, last_error: str | None = None) -> ScheduleRow:
    stamp = datetime(2026, 12, 18, tzinfo=UTC)
    return ScheduleRow(
        id=7,
        name="ping",
        description=None,
        trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=60),
        action="message",
        target_agent_uuid="0190a000-0000-7000-8000-00000000f002",
        message="hi",
        script_ref=None,
        script_text=None,
        created_by=None,
        timeout_seconds=60,
        enabled=enabled,
        next_fire_at=stamp if enabled else None,
        last_fired_at=None,
        last_error=last_error,
        created_at=stamp,
        updated_at=stamp,
    )


@pytest.mark.parametrize(
    ("enabled", "running", "paused", "status", "error"),
    [
        (True, False, None, "scheduled", "old"),
        (False, False, None, "stopped", "old"),
        (True, True, None, "running", "old"),
        (True, False, "RuntimeError: frozen", "paused", "RuntimeError: frozen"),
        (False, False, "RuntimeError: frozen", "stopped", "old"),
    ],
)
def test_every_reason_a_schedule_does_not_fire_is_visible(
    enabled: bool, running: bool, paused: str | None, status: str, error: str
) -> None:
    entry = entry_of(
        _row(enabled=enabled, last_error="old"),
        host="mini",
        scope_agent=None,
        alias=None,
        creator_alias=None,
        running=running,
        paused=paused,
    )
    assert (entry.status, entry.last_error) == (status, error)


def _waiting(failed: UUID, scope: UUID | None) -> tuple[tuple[UUID, int], ...]:
    return ((_OWNER, 2),) if scope is None else ((failed, 3),)


def _alias(agent: UUID) -> int | None:
    return 405 if agent == _OWNER else None


async def test_a_scope_that_cannot_be_listed_is_listed_as_an_issue(
    service: HostSchedulesService, tmp_path: Path
) -> None:
    (tmp_path / str(_OWNER)).mkdir()
    _ = (tmp_path / str(_OWNER) / "agent.db").write_bytes(b"")
    (tmp_path / f"{_OWNER}.db").mkdir()  # what the engine opens for _OWNER: unreadable
    failed = UUID(int=7)
    listing = replace(
        service,
        agents=lambda: (_OWNER,),
        agent_alias=_alias,
        undelivered=partial(_waiting, failed),
    )

    status, raw, _ = await listing.execute_local(HostSchedulePeerRequest(action="list"))

    snapshot = HostSchedulesSnapshot.model_validate_json(raw)
    assert status == 200 and [entry.name for entry in snapshot.schedules] == ["report"]
    issues = [(i.scope_agent, i.agent_id, i.reason) for i in snapshot.unavailable_scopes]
    machine = issues.pop()
    assert machine == (
        None,
        None,
        "node messages not delivered yet (the node outbox retries): 2 to an agent",
    )
    assert issues[0][:2] == (str(_OWNER), 405)
    assert issues[0][2].startswith("schedules are unreadable:")
    # An agent's own outbox holding messages it has not delivered is an issue of that agent.
    assert issues[1] == (
        str(_OWNER),
        405,
        f"agent messages not delivered yet (the agent outbox retries): 3 to agent {failed}",
    )
    assert len(issues) == 2


class _FailingEngine:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def snapshot(self, scope: object) -> tuple[()]:
        del scope
        raise self._error


def _peer_request(
    action: str, *, host: str = "mini", schedule_id: int = 1, **fields: object
) -> HostSchedulePeerRequest:
    target = (
        None if action == "list" else HostScheduleTarget(host=host, scope="machine", id=schedule_id)
    )
    return HostSchedulePeerRequest.model_validate({"action": action, "target": target, **fields})


def _peer_payload(
    action: str, *, sender_host: str = "air", host: str = "mini", schedule_id: int = 1
) -> bytes:
    request = _peer_request(action, host=host, schedule_id=schedule_id)
    return (
        HostSchedulePeerEnvelope.model_validate(
            {**request.model_dump(), "sender_host": sender_host},
        )
        .model_dump_json()
        .encode()
    )


def _schedule_exchange(
    handler: Callable[[httpx.Request], httpx.Response],
) -> AgentMessagePeerExchange:
    transport = httpx.MockTransport(handler)
    return AgentMessagePeerExchange(
        httpx.AsyncClient(transport=transport, trust_env=False),
        lambda _node: httpx.URL("http://air.ts.net:8280"),
    )


async def test_peer_route_rejects_malformed_and_oversized_requests(
    service: HostSchedulesService,
) -> None:
    exchange = _schedule_exchange(lambda _request: httpx.Response(500))
    _, peer = bind_schedule_peers(service, exchange, frozenset({"mini", "air"}))
    assert peer is not None
    try:
        status, body, _ = await peer.receive(b"x" * 20_000)
        assert (status, PeerErrorReply.model_validate_json(body)) == (
            413,
            PeerErrorReply(error="schedule request exceeds its limit"),
        )
        status, body, _ = await peer.receive(b'{"action":"list","extra":1}')
        assert (status, PeerErrorReply.model_validate_json(body)) == (
            400,
            PeerErrorReply(error="invalid host schedule peer request"),
        )
        status, body, _ = await peer.receive(
            b'{"action":"list","target":{"host":"mini","scope":"machine","id":1}}'
        )
        assert status == 400
        assert PeerErrorReply.model_validate_json(body).error == (
            "invalid host schedule peer request"
        )
        for sender in ("mini", "removed"):
            assert (await peer.receive(_peer_payload("get", sender_host=sender)))[0] == 403
        status, body, _ = await peer.receive(_peer_payload("get", host="air"))
        assert status == 400
        assert PeerErrorReply.model_validate_json(body).error == (
            "schedule request targets another host"
        )
    finally:
        await exchange.client.aclose()


async def test_peer_route_returns_owner_replies_for_every_action(
    service: HostSchedulesService,
) -> None:
    exchange = _schedule_exchange(lambda _request: httpx.Response(500))
    _, peer = bind_schedule_peers(service, exchange, frozenset({"mini", "air"}))
    assert peer is not None
    try:
        status, body, _ = await peer.receive(_peer_payload("list"))
        assert status == 200 and PeerSchedulesSnapshot.model_validate_json(body).schedules
        status, body, _ = await peer.receive(_peer_payload("get"))
        assert status == 200 and HostScheduleEntry.model_validate_json(body).id == 1
        status, body, _ = await peer.receive(_peer_payload("runs"))
        assert status == 200
        assert TypeAdapter(tuple[ScheduleRunView, ...]).validate_json(body) == ()
        status, body, _ = await peer.receive(_peer_payload("logs"))
        assert status == 200 and ScheduleLogsView.model_validate_json(body).source == "none"
        status, body, _ = await peer.receive(_peer_payload("get", schedule_id=999))
        assert (status, PeerErrorReply.model_validate_json(body).error) == (
            404,
            "Unknown schedule_id: 999",
        )
        status, body, _ = await peer.receive(_peer_payload("delete"))
        assert status == 200 and ScheduleDeleteReply.model_validate_json(body).status == "deleted"
    finally:
        await exchange.client.aclose()


@pytest.mark.parametrize(
    ("error", "expected"), [(ValueError("db busy"), 409), (OSError("disk"), 503)]
)
async def test_peer_route_maps_local_engine_failures(
    service: HostSchedulesService, error: Exception, expected: int
) -> None:
    exchange = _schedule_exchange(lambda _request: httpx.Response(500))
    _, peer = bind_schedule_peers(
        replace(service, engine=_FailingEngine(error)),  # type: ignore[arg-type]
        exchange,
        frozenset({"air"}),
    )
    try:
        status, body, _ = await peer.receive(_peer_payload("get"))
        assert status == expected
        assert PeerErrorReply.model_validate_json(body).error
    finally:
        await exchange.client.aclose()


async def test_peer_forward_preserves_remote_status_and_validates_replies(
    service: HostSchedulesService,
) -> None:
    for remote_status in (400, 404, 409, 413, 503):
        error_body = PeerErrorReply(error=f"remote {remote_status}").model_dump_json().encode()

        def respond(
            request: httpx.Request,
            status: int = remote_status,
            body: bytes = error_body,
        ) -> httpx.Response:
            assert request.url.path == "/host-local/host-schedules-peer"
            return httpx.Response(status, content=body)

        exchange = _schedule_exchange(respond)
        local, _ = bind_schedule_peers(service, exchange, frozenset({"mini", "air"}))
        assert local.peer is not None
        try:
            status, body, _ = await local.peer.forward("air", _peer_request("get"))
            assert (status, body) == (remote_status, error_body)
        finally:
            await exchange.client.aclose()

    def refused(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(503, content=b"{}")

    exchange = _schedule_exchange(refused)
    local, _ = bind_schedule_peers(service, exchange, frozenset({"mini", "air"}))
    assert local.peer is not None
    try:
        status, body, _ = await local.peer.forward("air", _peer_request("get"))
        assert status == 503 and PeerErrorReply.model_validate_json(body).error
    finally:
        await exchange.client.aclose()


def _schedule_entry(
    *,
    host: str,
    name: str,
    enabled: bool = True,
    scope_agent: str | None = None,
    schedule_id: int = 1,
) -> HostScheduleEntry:
    row = ScheduleRow(
        id=schedule_id,
        name=name,
        description=None,
        trigger=_EVERY,
        action="message",
        target_agent_uuid=str(_OWNER),
        message="tick",
        script_ref=None,
        script_text=None,
        created_by=None,
        timeout_seconds=600,
        enabled=enabled,
        next_fire_at=_NOW if enabled else None,
        last_fired_at=None,
        last_error=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    return entry_of(
        row,
        host=host,
        scope_agent=scope_agent,
        alias=None,
        creator_alias=None,
        running=False,
    )


def test_single_owner_schedule_detection_and_assertion() -> None:
    owners = {"memory-arbiter": "main-mini"}
    # OK: per-host schedule enabled on multiple hosts, single-owner enabled only on owner host,
    # disabled copy on another host, and local_agent schedule with the same name.
    ok_entries = (
        _schedule_entry(host="main-mini", name="memory-arbiter", enabled=True),
        _schedule_entry(host="laptop-air", name="memory-arbiter", enabled=False),
        _schedule_entry(host="laptop-air", name="memory-arbiter", scope_agent=str(_OWNER)),
        _schedule_entry(host="main-mini", name="harness-cli-update", enabled=True, schedule_id=2),
        _schedule_entry(host="laptop-air", name="harness-cli-update", enabled=True, schedule_id=2),
    )
    assert detect_single_owner_schedule_conflicts(ok_entries, single_owner_schedules=owners) == ()
    assert_single_owner_schedules(ok_entries, single_owner_schedules=owners)

    # Duplicate enabled hosts (pinned)
    dup_entries = (
        _schedule_entry(host="main-mini", name="memory-arbiter", enabled=True),
        _schedule_entry(host="laptop-air", name="memory-arbiter", enabled=True),
    )
    dup_conflicts = detect_single_owner_schedule_conflicts(
        dup_entries, single_owner_schedules=owners
    )
    assert len(dup_conflicts) == 1
    assert dup_conflicts[0].enabled_hosts == ("laptop-air", "main-mini")
    assert dup_conflicts[0].expected_host == "main-mini"
    with pytest.raises(FleetScheduleOwnershipError, match="multiple hosts"):
        assert_single_owner_schedules(dup_entries, single_owner_schedules=owners)

    # Duplicate enabled hosts (unpinned fleet single-owner)
    unpinned_conflicts = detect_single_owner_schedule_conflicts(
        dup_entries, fleet_single_owner_names=frozenset({"memory-arbiter"})
    )
    assert len(unpinned_conflicts) == 1
    assert unpinned_conflicts[0].expected_host is None

    # Wrong host enabled
    wrong_entries = (_schedule_entry(host="laptop-air", name="memory-arbiter", enabled=True),)
    wrong_conflicts = detect_single_owner_schedule_conflicts(
        wrong_entries, single_owner_schedules=owners
    )
    assert len(wrong_conflicts) == 1
    assert wrong_conflicts[0].enabled_hosts == ("laptop-air",)
    with pytest.raises(FleetScheduleOwnershipError, match="instead of designated owner"):
        assert_single_owner_schedules(wrong_entries, single_owner_schedules=owners)


async def test_bind_schedule_peers_surfaces_single_owner_conflicts_in_snapshot(
    service: HostSchedulesService,
) -> None:
    _ = service.engine.create(
        None,
        NewSchedule(
            name="memory-arbiter",
            description=None,
            trigger=_EVERY,
            action="message",
            timeout_seconds=600,
            target_agent_uuid=str(_OWNER),
            message="tick",
            script_ref=None,
            script_text=None,
            created_by=None,
            next_fire_at=_NOW,
        ),
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/host-local/host-schedules-peer"
        reply = PeerSchedulesSnapshot(
            node="air",
            observed_at=_NOW,
            schedules=(_schedule_entry(host="air", name="memory-arbiter", enabled=True),),
            unavailable_hosts=(),
        )
        return httpx.Response(200, content=reply.model_dump_json().encode())

    exchange = _schedule_exchange(respond)
    local, peer = bind_schedule_peers(
        service,
        exchange,
        frozenset({"mini", "air"}),
        single_owner_schedules={"memory-arbiter": "mini"},
    )
    try:
        # Local peer reply remains local-only (no cross-host conflict injected).
        local_status, local_body, _ = await peer.receive(_peer_payload("list"))
        assert local_status == 200
        assert PeerSchedulesSnapshot.model_validate_json(local_body).unavailable_scopes == ()

        # Aggregated Fleet read flags both hosts loudly in unavailable_scopes.
        status, body, _ = await local.list_schedules()
        assert status == 200
        snap = HostSchedulesSnapshot.model_validate_json(body)
        assert [(i.host, i.scope) for i in snap.unavailable_scopes] == [
            ("air", "machine"),
            ("mini", "machine"),
        ]
        assert all("multiple hosts" in i.reason for i in snap.unavailable_scopes)
    finally:
        await exchange.client.aclose()
