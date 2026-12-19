from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections.abc import Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter, ValidationError

from services.agent_runner.agent_host.invocation.host_schedules.contracts import (
    HOST_SCHEDULES_DELETE_PATH,
    HOST_SCHEDULES_ITEM_PATH,
    HOST_SCHEDULES_LOGS_PATH,
    HOST_SCHEDULES_RUN_NOW_PATH,
    HOST_SCHEDULES_RUNS_PATH,
    HOST_SCHEDULES_START_PATH,
    HOST_SCHEDULES_STOP_PATH,
    HostScheduleAction,
    HostScheduleLogsQuery,
    HostSchedulePeerRequest,
    HostScheduleRunsQuery,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    entry_of,
)
from services.agent_runner.agent_host.invocation.host_schedules.engine import (
    HostScheduleEngine,
    ScriptLaunch,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from services.agent_runner.agent_host.invocation.host_schedules.service import (
    HostSchedulesService,
)
from services.agent_runner.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    ScheduleRow,
    install_node_schedule_schema,
)

_OWNER = UUID("01936f7e-0000-7000-8000-000000000001")
_NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600)
_BODY: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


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
    with closing(sqlite3.connect(tmp_path / "host.db")) as conn:
        install_node_schedule_schema(conn)
    engine = HostScheduleEngine(
        _Databases(tmp_path),
        _Sink(),
        ScriptLaunch(Path(sys.executable), tmp_path, {"PATH": "/usr/bin:/bin"}, tmp_path / "work"),
        lambda: _NOW,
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


async def _post(
    service: HostSchedulesService, path: str, body: dict[str, object]
) -> tuple[int, object]:
    raw_body = json.dumps(body).encode()
    if path == "/host-local/host-schedules":
        status, raw, _ = await service.list_schedules()
        return status, json.loads(raw)
    actions: dict[str, HostScheduleAction] = {
        HOST_SCHEDULES_ITEM_PATH: "get",
        HOST_SCHEDULES_START_PATH: "start",
        HOST_SCHEDULES_STOP_PATH: "stop",
        HOST_SCHEDULES_RUN_NOW_PATH: "run_now",
        HOST_SCHEDULES_DELETE_PATH: "delete",
    }
    try:
        if path in actions:
            target = HostScheduleTarget.model_validate_json(raw_body)
            status, raw, _ = await service.apply_target(actions[path], target)
        elif path == HOST_SCHEDULES_RUNS_PATH:
            query = HostScheduleRunsQuery.model_validate_json(raw_body)
            status, raw, _ = await service.list_runs(query)
        elif path == HOST_SCHEDULES_LOGS_PATH:
            query = HostScheduleLogsQuery.model_validate_json(raw_body)
            status, raw, _ = await service.read_logs(query)
        else:
            raise AssertionError(f"unknown schedule route {path}")
    except ValidationError:
        return 400, {"error": "invalid schedule request"}
    return status, json.loads(raw)


_MACHINE: dict[str, object] = {"host": "mini", "scope": "machine", "id": 1}


async def test_start_stop_move_the_row_through_the_engine(service: HostSchedulesService) -> None:
    status, stopped = await _post(service, HOST_SCHEDULES_STOP_PATH, _MACHINE)
    assert status == 200 and _BODY.validate_python(stopped)["enabled"] is False
    status, started = await _post(service, HOST_SCHEDULES_START_PATH, _MACHINE)
    assert status == 200 and _BODY.validate_python(started)["enabled"] is True
    status, item = await _post(service, HOST_SCHEDULES_ITEM_PATH, _MACHINE)
    assert status == 200
    assert (_BODY.validate_python(item)["name"], _BODY.validate_python(item)["action"]) == (
        "report",
        "script",
    )


async def test_run_now_records_a_run_with_its_log_and_delete_removes_the_row(
    service: HostSchedulesService,
) -> None:
    status, _ran = await _post(service, HOST_SCHEDULES_RUN_NOW_PATH, _MACHINE)
    assert status == 200
    for _ in range(100):
        status, runs = await _post(service, HOST_SCHEDULES_RUNS_PATH, {**_MACHINE, "limit": 5})
        assert status == 200
        if isinstance(runs, list) and runs and runs[0]["ok"] is True:
            break
        time.sleep(0.1)
        _ = service.engine.tick()
    else:
        raise AssertionError("the run did not finish")
    status, logs = await _post(service, HOST_SCHEDULES_LOGS_PATH, {**_MACHINE, "lines": 20})
    assert status == 200 and "report-ran" in json.dumps(logs)
    status, _gone = await _post(service, HOST_SCHEDULES_DELETE_PATH, _MACHINE)
    assert status == 200
    status, _missing = await _post(service, HOST_SCHEDULES_ITEM_PATH, _MACHINE)
    assert status == 404


async def test_the_retired_external_scope_is_refused(service: HostSchedulesService) -> None:
    status, _body = await _post(
        service, HOST_SCHEDULES_DELETE_PATH, {"host": "mini", "scope": "external", "id": 1}
    )
    assert status == 400


def _row(*, enabled: bool, last_error: str | None = None) -> ScheduleRow:
    stamp = datetime(2026, 12, 18, tzinfo=UTC)
    return ScheduleRow(
        id=7,
        name="ping",
        description=None,
        trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=60),
        action="message",
        target_agent_uuid="01936f7e-0000-7000-8000-000000000002",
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


def _waiting(failed: UUID, scope: UUID | None) -> tuple[tuple[UUID, int, str | None], ...]:
    return ((_OWNER, 2, None),) if scope is None else ((failed, 3, None), (failed, 1, "gone"))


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

    status, raw, _ = await listing.execute_local_peer(HostSchedulePeerRequest(action="list"))

    snapshot = HostSchedulesSnapshot.model_validate_json(raw)
    assert status == 200 and [entry.name for entry in snapshot.schedules] == ["report"]
    issues = [(i.scope_agent, i.agent_id, i.reason) for i in snapshot.unavailable_scopes]
    machine = issues.pop()
    assert machine == (
        None,
        None,
        "node messages not delivered yet (the node outbox retries): 2 to agent 405",
    )
    assert issues[0][:2] == (str(_OWNER), 405)
    assert issues[0][2].startswith("schedules are unreadable:")
    # An agent's own outbox holding messages it has not delivered is an issue of that agent.
    assert issues[1] == (
        str(_OWNER),
        405,
        f"agent messages not delivered yet (the agent outbox retries): 3 to agent {failed}; "
        "agent messages dead-lettered (delete the agent_message_dead_letter row once handled): "
        f"1 to agent {failed} (gone)",
    )
    assert len(issues) == 2
