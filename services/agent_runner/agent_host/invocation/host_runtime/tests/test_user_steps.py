"""User routes: strict contracts, scope/placement refusals and mounted schedule rows."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections.abc import Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from base.clock import SYSTEM_TIMERS
from base.cluster.authority.peer_contract.tests.ids import CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.daemon.health import RouteHandler
from base.db.sqlite.schema import ensure_database
from base.db.sqlite.schemas.host import HOST_DB
from base.host.env.processes import ProcessHomes
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_runtime.routes import LocalRoutes
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
    NewSchedule,
    ScriptLaunch,
)
from services.agent_runner.agent_host.invocation.host_schedules.contracts import (
    HostSchedulesSnapshot,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)

_T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_SCHEDULE_NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_OTHER = UUID("0190a000-0000-7000-8000-000000000306")
_MACHINE: dict[str, object] = {"host": "mini", "scope": "machine", "id": 1}

type _RouteMap = dict[tuple[str, str], RouteHandler]


@dataclass
class _ScheduleDatabases:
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
        return ()


@dataclass
class _ScheduleSink:
    sent: list[tuple[UUID, str]] = field(default_factory=list[tuple[UUID, str]])

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        del owner, key
        self.sent.append((target, content))

    def from_node(self, target: UUID, key: str, content: str) -> None:
        del key
        self.sent.append((target, content))


@pytest.fixture
def schedule_routes(tmp_path: Path) -> tuple[_RouteMap, HostSchedulesService]:
    schedules = tmp_path / "schedules"
    schedules.mkdir()
    ensure_database(schedules / "host.db", HOST_DB, darwin=False, timeout_s=0)
    engine = HostScheduleEngine(
        _ScheduleDatabases(schedules),
        _ScheduleSink(),
        ScriptLaunch(
            Path(sys.executable),
            schedules,
            {"PATH": "/usr/bin:/bin"},
            schedules / "work",
            ProcessHomes(schedules, schedules, schedules),
            "mini",
            schedules / "schedule.sock",
        ),
        lambda: _SCHEDULE_NOW,
        timers=SYSTEM_TIMERS,
    )
    _ = engine.create(
        None,
        NewSchedule(
            name="report",
            description=None,
            trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600),
            action="script",
            timeout_seconds=30,
            next_fire_at=_SCHEDULE_NOW + timedelta(hours=1),
            created_by=None,
            script_text="print('report-ran')",
        ),
    )
    service = HostSchedulesService(
        node="mini",
        known_hosts=frozenset({"mini", "air"}),
        clock=lambda: _SCHEDULE_NOW,
        engine=engine,
        agent_state_dir=schedules,
        work_root=schedules / "work",
        agents=lambda: (),
        agent_alias=lambda _agent: None,
    )
    writes = _writes(tmp_path / "routes-host")

    async def run_turn(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("schedule routes run no turn")

    routes = LocalRoutes(
        writes,
        HostTurnExecutor(writes, run_turn, lambda: _T0),
        {},
        OriginPrincipal("user:fixture"),
        projection=ProjectionReader(writes, now=lambda: _T0),
        user_access=UserAccess(host_schedules=service),
    ).build(None)
    return routes, service


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _writes(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    (home / str(_AGENT)).mkdir(parents=True, exist_ok=True)
    writes.activate(_AGENT)
    record_local(writes.node.host_db, writes.node.local_node, _AGENT)
    return writes


def _routes(writes: HostLocalWrites, steps: HostSteps | None) -> LocalRoutes:
    async def no_turn(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not executed")

    return LocalRoutes(
        writes,
        HostTurnExecutor(writes, no_turn, lambda: _T0),
        {_AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal(f"user:{CLUSTER}"),
        projection=ProjectionReader(writes, now=lambda: _T0),
        steps=steps,
    )


async def _read_steps(routes: LocalRoutes, agent: UUID = _AGENT) -> tuple[int, bytes, str]:
    handler = routes.build(None)["POST", "/host-local/steps"]
    return await handler(json.dumps({"agent": str(agent)}).encode())


async def test_user_steps_route_reads_the_steps_snapshot(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: _T0)
    routes = _routes(writes, steps)
    status, raw, _ = await _read_steps(routes)
    assert status == 200
    empty = AgentStepsSnapshot.model_validate_json(raw)
    assert empty.steps == []
    snap = steps.set(
        _AGENT,
        [StepItemIn(title="Inspect", status="in_progress")],
        lambda _conn: None,
        goal="Inspect the change",
    )
    status, raw, _ = await _read_steps(routes)
    assert status == 200
    assert AgentStepsSnapshot.model_validate_json(raw) == snap


async def test_user_steps_route_refuses_other_agent_and_missing_store(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: _T0)
    routes = _routes(writes, steps)
    status, _, _ = await routes.apply_user(
        "steps",
        _AGENT,
        json.dumps({"agent": str(_OTHER)}).encode(),
        lambda _state: None,
    )
    assert status == 400
    missing_status, _, _ = await _read_steps(_routes(writes, None))
    assert missing_status == 404


async def _schedule_post(
    routes: _RouteMap, path: str, body: dict[str, object]
) -> tuple[int, object]:
    status, raw, _ = await routes["POST", path](json.dumps(body).encode())
    return status, json.loads(raw)


async def test_schedule_routes_mount_every_user_row(
    schedule_routes: tuple[_RouteMap, HostSchedulesService],
) -> None:
    routes, _service = schedule_routes
    for suffix in ("", "/item", "/start", "/stop", "/run-now", "/delete", "/runs", "/logs"):
        assert ("POST", f"/host-local/host-schedules{suffix}") in routes

    status, raw, _ = await routes["POST", "/host-local/host-schedules"](b" { } ")
    assert status == 200
    snapshot = HostSchedulesSnapshot.model_validate_json(raw)
    assert [entry.name for entry in snapshot.schedules] == ["report"]


async def test_schedule_routes_stop_start_and_read_a_row(
    schedule_routes: tuple[_RouteMap, HostSchedulesService],
) -> None:
    routes, _service = schedule_routes
    status, stopped = await _schedule_post(routes, "/host-local/host-schedules/stop", _MACHINE)
    assert status == 200 and isinstance(stopped, dict) and stopped["enabled"] is False
    status, started = await _schedule_post(routes, "/host-local/host-schedules/start", _MACHINE)
    assert status == 200 and isinstance(started, dict) and started["enabled"] is True
    status, item = await _schedule_post(routes, "/host-local/host-schedules/item", _MACHINE)
    assert status == 200 and isinstance(item, dict)
    assert (item["name"], item["action"]) == ("report", "script")


async def test_schedule_routes_run_now_logs_and_delete(
    schedule_routes: tuple[_RouteMap, HostSchedulesService],
) -> None:
    routes, service = schedule_routes
    status, _ran = await _schedule_post(routes, "/host-local/host-schedules/run-now", _MACHINE)
    assert status == 200
    for _ in range(100):
        status, runs = await _schedule_post(
            routes, "/host-local/host-schedules/runs", {**_MACHINE, "limit": 5}
        )
        if status == 200 and isinstance(runs, list) and runs and runs[0]["ok"] is True:
            break
        time.sleep(0.1)
        _ = service.engine.tick()
    else:
        raise AssertionError("the run did not finish")
    status, logs = await _schedule_post(
        routes, "/host-local/host-schedules/logs", {**_MACHINE, "lines": 20}
    )
    assert status == 200 and "report-ran" in json.dumps(logs)
    status, _gone = await _schedule_post(routes, "/host-local/host-schedules/delete", _MACHINE)
    assert status == 200
    status, _missing = await _schedule_post(routes, "/host-local/host-schedules/item", _MACHINE)
    assert status == 404


async def test_schedule_routes_reject_malformed_bodies_generically(
    schedule_routes: tuple[_RouteMap, HostSchedulesService],
) -> None:
    routes, _service = schedule_routes
    for path, body in (
        ("/host-local/host-schedules", b'{"unexpected":true}'),
        ("/host-local/host-schedules/delete", b"not json"),
        (
            "/host-local/host-schedules/delete",
            json.dumps({"host": "mini", "scope": "external", "id": 1}).encode(),
        ),
        (
            "/host-local/host-schedules/runs",
            json.dumps({**_MACHINE, "limit": 0}).encode(),
        ),
    ):
        status, raw, _ = await routes["POST", path](body)
        assert status == 400, (path, body)
        assert json.loads(raw) == {"error": "invalid request payload"}, (path, body)
