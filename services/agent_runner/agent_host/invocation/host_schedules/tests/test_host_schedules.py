from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.agents.inbox.sqlite_store import install_inbox_schema
from base.api_contracts.web.schedules import ScheduleLogsView, ScheduleRunView
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_link,
    signed_membership,
)
from base.cluster.authority.peer_contract.trust import body_digest
from base.daemon.health import RouteHandler
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    import_host_schedule,
    install_host_schedule_schema,
)
from base.daemon.schedules.host_read import ScheduleReadSeed, seed_host_schedule_reads
from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionStoreResult,
)
from base.daemon.schedules.sqlite_store import (
    claim_occurrence,
    install_occurrence_schema,
    read_occurrence,
    transition_occurrence,
)
from base.db.sqlite.write import write_transaction
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules.contracts import (
    HOST_SCHEDULES_DELETE_PATH,
    HOST_SCHEDULES_ITEM_PATH,
    HOST_SCHEDULES_LIST_PATH,
    HOST_SCHEDULES_LOGS_PATH,
    HOST_SCHEDULES_PEER_PATH,
    HOST_SCHEDULES_RUN_NOW_PATH,
    HOST_SCHEDULES_RUNS_PATH,
    HOST_SCHEDULES_START_PATH,
    HOST_SCHEDULES_STOP_PATH,
    HostScheduleEntry,
    HostSchedulePeerRequest,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    format_schedule_key,
)
from services.agent_runner.agent_host.invocation.host_schedules.peer import (
    PEER_QUERY_TIMEOUT_S,
    HostSchedulesPeer,
)
from services.agent_runner.agent_host.invocation.host_schedules.service import HostSchedulesService
from services.wake.schedule_manager.host_local import HostScheduleRunner

_NOW = datetime.now(UTC)
_RUNS_LIST: TypeAdapter[list[ScheduleRunView]] = TypeAdapter(list[ScheduleRunView])


class _WakeRecorder:
    def wake(self, agent: UUID) -> None:
        del agent


class _LocalMachinePort:
    def __init__(self, db_path: Path, state_dir: Path, node: str) -> None:
        self._db_path = db_path
        self._state_dir = state_dir
        self._node = node
        self._custody = CustodyGate(is_host=True, frozen=False, host_generation=0)

    def schedule_state(self, owner: str, /) -> Path:
        del owner
        return self._state_dir

    @contextmanager
    def schedule_transaction(
        self, owner: str, /, *, write: bool
    ) -> Generator[tuple[sqlite3.Connection, CustodyGate]]:
        del owner
        if write:
            with write_transaction(self._db_path, darwin=False, timeout_s=5.0) as conn:
                yield conn, self._custody
        else:
            conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                yield conn, self._custody
            finally:
                conn.close()

    def occurrence_store(
        self, owner: str, /, *, settle_while_frozen: bool = False
    ) -> OccurrenceStorePort:
        del owner, settle_while_frozen
        return self

    def start_occurrence[Run](
        self,
        owner: str,
        /,
        key: OccurrenceKey,
        *,
        start: Callable[[OccurrenceRecord], Run],
        admitted_at: datetime | None = None,
    ) -> tuple[ClaimStoreResult, Run | None]:
        with self.schedule_transaction(owner, write=True) as (conn, custody):
            claim = claim_occurrence(conn, key, custody, admitted_at=admitted_at)
        if not claim.inserted or claim.record is None:
            return claim, None
        return claim, start(claim.record)

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        with self.schedule_transaction(self._node, write=False) as (conn, _):
            return read_occurrence(conn, key)

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
        with self.schedule_transaction(self._node, write=True) as (conn, custody):
            return claim_occurrence(conn, key, custody)

    def transition_occurrence(
        self, key: OccurrenceKey, transition: OccurrenceTransition, *, expected_generation: int
    ) -> TransitionStoreResult:
        with self.schedule_transaction(self._node, write=True) as (conn, custody):
            existing = read_occurrence(conn, key)
            if existing is None:
                raise KeyError(key)
            return transition_occurrence(
                conn, existing, transition, custody, expected_generation=expected_generation
            )


class _FakeExternalBackend:
    def __init__(self, host: str) -> None:
        self.host = host
        self.entry: HostScheduleEntry | None = HostScheduleEntry(
            schedule_key=format_schedule_key(host, "external", 1),
            host=host,
            scope="external",
            scope_agent=None,
            id=1,
            name=f"{host}-external-job",
            description="ext",
            command="message",
            enabled=True,
            status="scheduled",
            last_error=None,
            created_at=_NOW,
            updated_at=_NOW,
            machine=host,
            agent_id=None,
            created_by_agent_id=None,
            managed=False,
            trigger_kind="every",
            run_at=None,
            cron_expr=None,
            interval_seconds=120,
            timezone="UTC",
            timeout_seconds=60,
            next_launch_at=_NOW + timedelta(minutes=2),
        )

    async def list_entries(self) -> tuple[HostScheduleEntry, ...]:
        return () if self.entry is None else (self.entry,)

    async def get_entry(self, schedule_id: int) -> HostScheduleEntry | None:
        if self.entry is None or self.entry.id != schedule_id:
            return None
        return self.entry

    async def manage_entry(
        self, schedule_id: int, action: Literal["enable", "disable", "cancel", "run_now"]
    ) -> HostScheduleEntry:
        if self.entry is None or self.entry.id != schedule_id:
            raise LookupError(f"Unknown schedule_id: {schedule_id}")
        if action == "cancel":
            deleted = self.entry
            self.entry = None
            return deleted
        enabled = action == "enable" if action in {"enable", "disable"} else self.entry.enabled
        self.entry = self.entry.model_copy(
            update={"enabled": enabled, "status": "scheduled" if enabled else "stopped"}
        )
        return self.entry


def _make_writes(root: Path, node: str) -> HostLocalWrites:
    root.mkdir(parents=True, exist_ok=True)
    agent_dir = root / "agents"
    agent_dir.mkdir(parents=True, exist_ok=True)
    node_db = root / "node.db"
    genesis = signed_membership()
    membership = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), body_digest(genesis.signing_bytes())
    )
    writes = HostLocalWrites(
        node=HostLocalNode(
            agent_state_dir=agent_dir,
            node_database=node_db,
            membership=membership,
            local_node=node,
            darwin=False,
            timeout_s=5.0,
            commit_gate=threading.Lock(),
        ),
        admit_inbound=lambda _p, _a: True,
        waker=_WakeRecorder(),
    )
    writes.append_membership(genesis)
    return writes


def _seed_sqlite_schedule(
    conn: sqlite3.Connection,
    *,
    schedule_id: int,
    name: str,
    script: str,
    machine: str,
    host_agent_id: int | None,
    generation: int,
) -> str:
    install_occurrence_schema(conn)
    install_host_schedule_schema(conn)
    next_launch = _NOW + timedelta(hours=1)
    definition = HostScheduleDefinition(
        schedule_id=schedule_id,
        trigger_kind="every",
        script=script,
        timeout_seconds=30,
        next_launch_at=next_launch,
        enabled=True,
        run_at=None,
        cron_expr=None,
        interval_seconds=3600,
        timezone="UTC",
        secret_env_vars=(),
    )
    seed = ScheduleReadSeed(
        id=schedule_id,
        name=name,
        description="test schedule",
        enabled=True,
        status="scheduled",
        last_error=None,
        created_at=_NOW - timedelta(hours=1),
        updated_at=_NOW,
        created_by_agent_id=1 if host_agent_id is not None else None,
        next_launch_at=next_launch,
    )
    import_host_schedule(conn, definition)
    seed_host_schedule_reads(
        conn, machine=machine, host_agent_id=host_agent_id, generation=generation, rows=(seed,)
    )
    return definition.approval_digest


def _setup_agent_db(writes: HostLocalWrites, node: str, *, schedule_id: int) -> str:
    agent_db = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    agent_db.parent.mkdir(parents=True, exist_ok=True)
    link = signed_link(index=0, host=node, kind=LinkKind.BIRTH, previous=None, signer=node)
    with write_transaction(agent_db, darwin=False, timeout_s=5.0) as conn:
        install_inbox_schema(conn)
    writes.activate(AGENT, (link,))
    with writes.schedule_transaction(AGENT, write=True) as (conn, custody):
        return _seed_sqlite_schedule(
            conn,
            schedule_id=schedule_id,
            name=f"{node}-agent-job",
            script=f"print('{node}-agent-ran-ok')",
            machine=node,
            host_agent_id=1,
            generation=custody.host_generation,
        )


def _setup_machine_db(root: Path, *, schedule_id: int, node: str) -> tuple[_LocalMachinePort, str]:
    db_path = root / "machine.sqlite3"
    state_dir = root / "machine-runs"
    state_dir.mkdir(parents=True, exist_ok=True)
    port = _LocalMachinePort(db_path, state_dir, node)
    with port.schedule_transaction(node, write=True) as (conn, custody):
        digest = _seed_sqlite_schedule(
            conn,
            schedule_id=schedule_id,
            name=f"{node}-machine-job",
            script=f"print('{node}-machine-ran-ok')",
            machine=node,
            host_agent_id=None,
            generation=custody.host_generation,
        )
    return port, digest


def _build_service(
    root: Path,
    node: str,
    *,
    with_agent: bool,
    with_external: bool,
    exchange: AgentMessagePeerExchange | None = None,
    endpoints: frozenset[str] = frozenset(),
    spawn_task: Callable[[Coroutine[object, object, None]], object] | None = None,
) -> HostSchedulesService:
    root = root.resolve()
    writes = _make_writes(root, node)
    ws = root / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    meiva_home = root / "meiva-home"
    meiva_home.mkdir(parents=True, exist_ok=True)
    launch_env = {"MEIVA_HOME": str(meiva_home), "PYTHONUNBUFFERED": "1"}

    m_port, m_digest = _setup_machine_db(root, schedule_id=1, node=node)
    m_runner = HostScheduleRunner[str](
        host=m_port,
        interpreter=Path(sys.executable),
        launch_env=launch_env,
        now=lambda: datetime.now(UTC),
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _scope, _sid, got: got == m_digest,
        resolve_secrets=lambda _scope, _sid, _names: {},
    )
    a_runner: HostScheduleRunner[UUID] | None = None
    a_workspaces: dict[UUID, Path] = {}
    agents_list: tuple[UUID, ...] = ()
    if with_agent:
        a_digest = _setup_agent_db(writes, node, schedule_id=1)
        a_runner = HostScheduleRunner[UUID](
            host=writes,
            interpreter=Path(sys.executable),
            launch_env=launch_env,
            now=lambda: datetime.now(UTC),
            process_control=SYSTEM_PROCESS_CONTROL,
            permit_script=lambda _scope, _sid, got: got == a_digest,
            resolve_secrets=lambda _scope, _sid, _names: {},
        )
        a_workspaces = {AGENT: ws}
        agents_list = (AGENT,)

    service = HostSchedulesService(
        node=node,
        read_trust=writes.read_membership_snapshot,
        clock=lambda: datetime.now(UTC),
        writes=writes,
        agents=lambda: agents_list,
        agent_alias=lambda uid: 1 if uid == AGENT else None,
        machine_host=m_port,
        machine_runner=m_runner,
        machine_workspace=ws,
        agent_runner=a_runner,
        agent_workspaces=a_workspaces,
        external=_FakeExternalBackend(node) if with_external else None,
        spawn_task=spawn_task,
    )
    return service if exchange is None else service.with_peer(exchange, endpoints)


type _RouteMap = Mapping[tuple[str, str], RouteHandler]


async def _assert_stop_start_and_delete(routes: _RouteMap) -> None:
    air_stop_payload = (
        HostScheduleTarget(host="air", scope="machine", id=1).model_dump_json().encode()
    )
    s_code, s_body, _ = await routes[("POST", HOST_SCHEDULES_STOP_PATH)](air_stop_payload)
    assert s_code == 200
    assert HostScheduleEntry.model_validate_json(s_body).enabled is False

    mini_item_payload = (
        HostScheduleTarget(host="mini", scope="machine", id=1).model_dump_json().encode()
    )
    i_code, i_body, _ = await routes[("POST", HOST_SCHEDULES_ITEM_PATH)](mini_item_payload)
    assert i_code == 200
    assert HostScheduleEntry.model_validate_json(i_body).enabled is True

    st_code, st_body, _ = await routes[("POST", HOST_SCHEDULES_START_PATH)](air_stop_payload)
    assert st_code == 200
    assert HostScheduleEntry.model_validate_json(st_body).enabled is True

    d1_code, _, _ = await routes[("POST", HOST_SCHEDULES_DELETE_PATH)](mini_item_payload)
    assert d1_code == 409
    ext_payload = HostScheduleTarget(host="mini", scope="external", id=1).model_dump_json().encode()
    d2_code, _, _ = await routes[("POST", HOST_SCHEDULES_DELETE_PATH)](ext_payload)
    assert d2_code == 200


async def _assert_agent_run_now_and_logs(routes: _RouteMap) -> None:
    agent_target = (
        HostScheduleTarget(host="mini", scope="local_agent", id=1, scope_agent=AGENT)
        .model_dump_json()
        .encode()
    )
    rn_code, _, _ = await routes[("POST", HOST_SCHEDULES_RUN_NOW_PATH)](agent_target)
    assert rn_code == 200

    runs: list[ScheduleRunView] = []
    for _ in range(160):
        r_code, runs_raw, _ = await routes[("POST", HOST_SCHEDULES_RUNS_PATH)](agent_target)
        assert r_code == 200
        runs = _RUNS_LIST.validate_json(runs_raw)
        if any(row.ok is True for row in runs):
            break
        await asyncio.sleep(0.05)
    assert any(row.ok is True for row in runs), f"unexpected runs: {runs}"

    l_code, l_body, _ = await routes[("POST", HOST_SCHEDULES_LOGS_PATH)](agent_target)
    assert l_code == 200
    logs = ScheduleLogsView.model_validate_json(l_body)
    assert logs.source == "latest"
    assert any("mini-agent-ran-ok" in line for line in logs.lines)


async def test_host_schedules_aggregates_disambiguates_routes_and_runs_now(
    tmp_path: Path,
) -> None:
    air = _build_service(tmp_path / "air", "air", with_agent=False, with_external=False)
    air_peer = HostSchedulesPeer(
        node="air",
        endpoints=frozenset(),
        exchange=AgentMessagePeerExchange(
            client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404))),
            endpoint_for=lambda _n: httpx.URL("http://air:9001"),
        ),
        handle_local=air.execute_local_peer,
    )

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "air" and request.url.path == HOST_SCHEDULES_PEER_PATH:
            status, body, media = await air_peer.receive(request.content)
            return httpx.Response(
                status, stream=httpx.ByteStream(body), headers={"content-type": media}
            )
        return httpx.Response(503, stream=httpx.ByteStream(b'{"error":"down"}'))

    async with (
        asyncio.TaskGroup() as tasks,
        httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)) as client,
    ):
        exchange = AgentMessagePeerExchange(
            client=client,
            endpoint_for=lambda node: httpx.URL(f"http://{node}:9001"),
            local_node="mini",
        )
        mini = _build_service(
            tmp_path / "mini",
            "mini",
            with_agent=True,
            with_external=True,
            exchange=exchange,
            endpoints=frozenset({"air", "laptop-air"}),
            spawn_task=tasks.create_task,
        )
        routes = mini.routes()

        status, body, _ = await routes[("POST", HOST_SCHEDULES_LIST_PATH)](b"{}")
        assert status == 200
        snap = HostSchedulesSnapshot.model_validate_json(body)
        assert snap.unavailable_nodes == ("laptop-air",)
        assert [(s.host, s.scope, s.id) for s in snap.schedules] == [
            ("air", "machine", 1),
            ("mini", "external", 1),
            ("mini", "local_agent", 1),
            ("mini", "machine", 1),
        ]
        assert len({s.schedule_key for s in snap.schedules}) == 4
        await _assert_stop_start_and_delete(routes)
        await _assert_agent_run_now_and_logs(routes)


async def test_host_schedules_peer_query_uses_bounded_timeout(tmp_path: Path) -> None:
    assert PEER_QUERY_TIMEOUT_S == 5.0

    async def slow_handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10.0)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
        exchange = AgentMessagePeerExchange(
            client=client,
            endpoint_for=lambda node: httpx.URL(f"http://{node}:9001"),
            local_node="mini",
        )
        mini = _build_service(
            tmp_path / "mini",
            "mini",
            with_agent=False,
            with_external=False,
            exchange=exchange,
            endpoints=frozenset({"air", "laptop-air"}),
        )
        start = time.monotonic()
        status, body, _ = await mini.routes()[("POST", HOST_SCHEDULES_LIST_PATH)](b"{}")
        elapsed = time.monotonic() - start
        assert status == 200
        assert elapsed < 6.5
        snap = HostSchedulesSnapshot.model_validate_json(body)
        assert snap.unavailable_nodes == ("air", "laptop-air")
        assert [(s.host, s.scope, s.id) for s in snap.schedules] == [("mini", "machine", 1)]


async def test_host_schedules_exposes_host_local_routes_only(tmp_path: Path) -> None:
    service = _build_service(tmp_path / "mini", "mini", with_agent=False, with_external=False)
    routes = service.routes()
    for host_path in (
        HOST_SCHEDULES_LIST_PATH,
        HOST_SCHEDULES_ITEM_PATH,
        HOST_SCHEDULES_START_PATH,
        HOST_SCHEDULES_STOP_PATH,
        HOST_SCHEDULES_RUN_NOW_PATH,
        HOST_SCHEDULES_DELETE_PATH,
        HOST_SCHEDULES_RUNS_PATH,
        HOST_SCHEDULES_LOGS_PATH,
    ):
        assert host_path.startswith("/host-local/")
        assert ("POST", host_path) in routes
        # domain-owner-ok: verifies removed legacy /owner-local/ route prefix is rejected
        legacy_path = host_path.replace("/host-local/", "/owner-local/", 1)
        assert ("POST", legacy_path) not in routes

    host_resp = await routes["POST", "/host-local/host-schedules"](b"{}")
    assert host_resp[0] == 200
    snap = HostSchedulesSnapshot.model_validate_json(host_resp[1])
    assert [(s.host, s.scope, s.id) for s in snap.schedules] == [("mini", "machine", 1)]


async def _list_snapshot(service: HostSchedulesService) -> HostSchedulesSnapshot:
    status, body, _ = await service.read_list(b"{}")
    assert status == 200
    return HostSchedulesSnapshot.model_validate_json(body)


async def test_host_schedules_agent_db_stamp_cache_hits_and_invalidates(tmp_path: Path) -> None:
    root = (tmp_path / "mini").resolve()
    writes = _make_writes(root, "mini")
    _ = _setup_agent_db(writes, "mini", schedule_id=1)
    agent_db = writes.node.agent_state_dir / str(AGENT) / "agent.db"

    service = HostSchedulesService(
        node="mini",
        read_trust=writes.read_membership_snapshot,
        clock=lambda: datetime.now(UTC),
        writes=writes,
        agents=lambda: (AGENT,),
        agent_alias=lambda uid: 1 if uid == AGENT else None,
    )
    snap1 = await _list_snapshot(service)
    assert len(snap1.schedules) == 1
    assert snap1.schedules[0].enabled is True

    # Unreadable agent.db keeps identical mtime/size; cache hit skips opening SQLite.
    orig_mode = agent_db.stat().st_mode
    agent_db.chmod(0o000)
    try:
        assert (await _list_snapshot(service)).schedules == snap1.schedules
    finally:
        agent_db.chmod(orig_mode)

    # Writing to agent.db updates DB/WAL stamp and invalidates the cache immediately.
    stop_payload = (
        HostScheduleTarget(host="mini", scope="local_agent", id=1, scope_agent=AGENT)
        .model_dump_json()
        .encode()
    )
    s_code, _, _ = await service.routes()[("POST", HOST_SCHEDULES_STOP_PATH)](stop_payload)
    assert s_code == 200
    assert (await _list_snapshot(service)).schedules[0].enabled is False


async def test_host_schedules_agent_db_cache_tracks_alias_and_evicts_removed(
    tmp_path: Path,
) -> None:
    root = (tmp_path / "mini").resolve()
    writes = _make_writes(root, "mini")
    _ = _setup_agent_db(writes, "mini", schedule_id=1)
    agent_db = writes.node.agent_state_dir / str(AGENT) / "agent.db"

    active_agents: list[UUID] = [AGENT]
    current_alias: list[int | None] = [1]
    service = HostSchedulesService(
        node="mini",
        read_trust=writes.read_membership_snapshot,
        clock=lambda: datetime.now(UTC),
        writes=writes,
        agents=lambda: tuple(active_agents),
        agent_alias=lambda uid: current_alias[0] if uid == AGENT else None,
    )
    assert (await _list_snapshot(service)).schedules[0].agent_id == 1

    # Alias change invalidates cached entry for that agent.
    current_alias[0] = 42
    assert (await _list_snapshot(service)).schedules[0].agent_id == 42

    # Removing an agent evicts it from the cache (re-adding while unreadable misses SQLite).
    active_agents.clear()
    assert (await _list_snapshot(service)).schedules == ()
    active_agents.append(AGENT)
    orig_mode = agent_db.stat().st_mode
    agent_db.chmod(0o000)
    try:
        assert (await _list_snapshot(service)).schedules == ()
    finally:
        agent_db.chmod(orig_mode)


async def test_host_schedules_with_peer_shares_agent_db_cache(tmp_path: Path) -> None:
    root = (tmp_path / "mini").resolve()
    writes = _make_writes(root, "mini")
    _ = _setup_agent_db(writes, "mini", schedule_id=1)
    agent_db = writes.node.agent_state_dir / str(AGENT) / "agent.db"

    base = HostSchedulesService(
        node="mini",
        read_trust=writes.read_membership_snapshot,
        clock=lambda: datetime.now(UTC),
        writes=writes,
        agents=lambda: (AGENT,),
        agent_alias=lambda uid: 1 if uid == AGENT else None,
    )

    async def noop_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(noop_handler)) as client:
        exchange = AgentMessagePeerExchange(
            client=client,
            endpoint_for=lambda node: httpx.URL(f"http://{node}:9001"),
            local_node="mini",
        )
        peered = base.with_peer(exchange, frozenset())
        assert PEER_QUERY_TIMEOUT_S == 5.0

        s1, b1, _ = await peered.read_list(b"{}")
        assert s1 == 200
        assert len(HostSchedulesSnapshot.model_validate_json(b1).schedules) == 1

        # Remote peer handler (bound to base.execute_local_peer) reuses the shared cache
        # without opening SQLite when agent.db is unchanged.
        orig_mode = agent_db.stat().st_mode
        agent_db.chmod(0o000)
        try:
            s2, b2, _ = await base.execute_local_peer(HostSchedulePeerRequest(action="list"))
            assert s2 == 200
            assert len(HostSchedulesSnapshot.model_validate_json(b2).schedules) == 1

            s3, b3, _ = await peered.read_list(b"{}")
            assert s3 == 200
            assert len(HostSchedulesSnapshot.model_validate_json(b3).schedules) == 1
        finally:
            agent_db.chmod(orig_mode)
