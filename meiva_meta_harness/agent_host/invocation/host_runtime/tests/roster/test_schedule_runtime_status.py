"""End-to-end tests wiring `HostScheduleEngine` runtime state into `ActiveSchedule`."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import ActiveSchedule, LiveOperations
from base.clock import SYSTEM_TIMERS
from base.host.env.processes import ProcessHomes
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    background,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    ScheduleRuntimeState,
    project_active_schedules,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    NewSchedule,
    ScheduleRow,
    ScriptLaunch,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.engine import RESCAN
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import RunState, ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.storage.schemas.host import HOST_DB

_T0 = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
_PARENT = UUID("0190c000-0000-7000-8000-000000000001")
_HIDDEN = UUID("0190c000-0000-7000-8000-000000000002")
_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300)
_AT = ScheduleTrigger(kind="at", timezone="UTC", run_at=_T0)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


class _NoSink:
    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        del owner, target, key, content

    def from_node(self, target: UUID, key: str, content: str) -> None:
        del target, key, content


@dataclass
class _Clock:
    at: datetime = _T0

    def __call__(self) -> datetime:
        return self.at


@dataclass
class _Databases:
    writes: HostLocalWrites
    agents: tuple[UUID, ...]
    broken_agents: set[UUID] = field(default_factory=set)

    @contextmanager
    def host_transaction(self, *, write: bool) -> Generator[Connection]:
        node = self.writes.node
        if write:
            with HOST_DB.write(node.host_db, darwin=node.darwin, timeout_s=node.timeout_s) as conn:
                yield conn
        else:
            with HOST_DB.read(node.host_db, timeout_s=node.timeout_s) as conn:
                yield conn

    def agent_transaction(self, agent: UUID, *, write: bool) -> AbstractContextManager[Connection]:
        if agent in self.broken_agents:
            raise OSError("agent database temporarily unreadable")
        return self.writes.schedule_connection(agent, write=write)

    def active_agents(self) -> tuple[UUID, ...]:
        return self.agents


def _script_schedule(
    owner: UUID,
    script: str,
    *,
    name: str = "poll",
    trigger: ScheduleTrigger = _EVERY,
    next_fire_at: datetime | None = _T0,
    timeout_seconds: int = 60,
) -> NewSchedule:
    return NewSchedule(
        name=name,
        description=None,
        trigger=trigger,
        action="script",
        timeout_seconds=timeout_seconds,
        next_fire_at=next_fire_at,
        created_by=f"agent:{owner}",
        script_text=script,
    )


def _stored(
    schedule_id: int,
    *,
    name: str = "poll",
    enabled: bool = True,
    last_error: str | None = None,
    trigger_kind: str = "every",
) -> ScheduleRow:
    trigger = _AT if trigger_kind == "at" else _EVERY
    return ScheduleRow(
        id=schedule_id,
        name=name,
        description=None,
        trigger=trigger,
        action="script",
        target_agent_uuid=None,
        message=None,
        script_ref=None,
        script_text="pass",
        created_by=f"agent:{_PARENT}",
        timeout_seconds=60,
        enabled=enabled,
        next_fire_at=_T0 if enabled else None,
        last_fired_at=None,
        last_error=last_error,
        created_at=_T0,
        updated_at=_T0,
    )


def _make_rig(
    tmp_path: Path,
) -> tuple[HostLocalWrites, _Databases, _Clock, HostScheduleEngine, UserActivity]:
    import sys

    root = tmp_path.resolve()
    node = HostLocalNode(
        root, root / "host.db", "sched-test", frozenset({"fixture"}), "fixture", False, 5.0, Lock()
    )
    writes = HostLocalWrites(node, lambda _p, _a: False, _NoWake())
    for agent in (_PARENT, _HIDDEN):
        (root / str(agent)).mkdir()
        writes.activate(agent)
        record_hosted(node.host_db, agent)
    workspaces = root / "workspaces"
    workspaces.mkdir()
    for agent in (_PARENT, _HIDDEN):
        (workspaces / str(agent)).mkdir()
    clock = _Clock()
    dbs = _Databases(writes, (_PARENT, _HIDDEN))
    launch = ScriptLaunch(
        interpreter=Path(sys.executable),
        environ={},
        homes=ProcessHomes(user_home=root, host_home=root, meiva_home=root),
        node="fixture",
        sdk_socket=root / "sdk.sock",
        agent_workspace=lambda owner: workspaces / str(owner),
        work_root=root / "node-schedules",
        builtins=dict,
    )
    engine = HostScheduleEngine(
        dbs,
        _NoSink(),
        launch,
        clock,
        timers=SYSTEM_TIMERS,
        process_control=SYSTEM_PROCESS_CONTROL,
        on_change=writes.changes.mark_schedule_runtime,
    )
    aliases = {_PARENT: 1, _HIDDEN: 2}
    activity = UserActivity(
        writes,
        {_PARENT: Harness.MEIVA, _HIDDEN: Harness.MEIVA},
        aliases.get,
        background(),
        {},
        {_HIDDEN: WorkerIdentity(_PARENT, "worker", False, None)},
        birth_displays=lambda agent: agent == _PARENT,
        running_turn_id=lambda _agent: None,
        schedule_runtime=engine.runtime_state,
    )
    return writes, dbs, clock, engine, activity


def _wait_settled(engine: HostScheduleEngine, owner: UUID, schedule_id: int) -> RunState:
    for _ in range(500):
        _ = engine.tick()
        runs = engine.runs(owner, schedule_id, limit=1)
        if runs and runs[0].state is not RunState.RUNNING:
            return runs[0].state
        time.sleep(0.02)
    raise AssertionError("schedule run did not settle")


def _no_roots(
    _birth: object, _nested: object, _listed: object, _hosted: object
) -> tuple[UUID, ...]:
    return ()


def _active_by_id(schedules: tuple[ActiveSchedule, ...] | None) -> dict[int, ActiveSchedule]:
    return {row.id: row for row in (schedules or ()) if row.id is not None}


def test_project_active_schedules_priority_and_filtering() -> None:
    rows = (
        _stored(1, name="disabled-idle", enabled=False, last_error="old"),
        _stored(2, name="running-oneshot", enabled=False, last_error="stale", trigger_kind="at"),
        _stored(3, name="paused-with-error", enabled=True, last_error="db-err"),
        _stored(4, name="running-in-paused", enabled=True, last_error="stale"),
    )
    assert project_active_schedules(None) is None
    assert project_active_schedules((rows[0],)) is None

    paused_rt = ScheduleRuntimeState(running_ids=frozenset({2, 4}), paused="scope unreadable")
    projected = _active_by_id(project_active_schedules(rows, paused_rt))
    assert set(projected) == {2, 3, 4}
    assert (projected[2].status, projected[2].last_error) == ("running", None)
    assert (projected[4].status, projected[4].last_error) == ("running", None)
    assert (projected[3].status, projected[3].last_error) == ("paused", "scope unreadable")

    healthy_rt = ScheduleRuntimeState()
    recovered = _active_by_id(project_active_schedules(rows, healthy_rt))
    assert set(recovered) == {3, 4}
    assert (recovered[3].status, recovered[3].last_error) == ("error", "db-err")
    assert (recovered[4].status, recovered[4].last_error) == ("error", "stale")


def test_engine_lifecycle_running_error_recovery_and_stale_error(tmp_path: Path) -> None:
    writes, _dbs, clock, engine, activity = _make_rig(tmp_path)
    try:
        with writes.changes.hear_commits(writes.node.host_db.parent):
            row = engine.create(_PARENT, _script_schedule(_PARENT, "raise SystemExit('boom')"))

            async def read_parent() -> dict[int, ActiveSchedule]:
                pass_data = await activity.read_roster_pass(
                    (_PARENT, _HIDDEN),
                    LiveOperations(stop=False),
                    select_listed=lambda _recs, _w: (_PARENT,),
                    select_roots=_no_roots,
                )
                return _active_by_id(pass_data.agents[0].active_schedules)

            # Scheduled before first fire.
            initial = asyncio.run(read_parent())
            assert (initial[row.id].status, initial[row.id].last_error) == ("scheduled", None)

            # Fail the run -> status becomes error with real last_error.
            assert _wait_settled(engine, _PARENT, row.id) is RunState.FAILED
            failed = asyncio.run(read_parent())
            assert failed[row.id].status == "error"
            assert "boom" in (failed[row.id].last_error or "")

            # Fix script and trigger run_now -> running hides stale last_error while executing.
            with writes.schedule_connection(_PARENT, write=True) as conn:
                _ = conn.execute(
                    "UPDATE schedules SET script_text = ? WHERE id = ?",
                    ("import time; time.sleep(60)", row.id),
                )
            _ = engine.run_now(_PARENT, row.id)
            assert row.id in engine.runtime_state(_PARENT).running_ids
            running = asyncio.run(read_parent())
            assert (running[row.id].status, running[row.id].last_error) == ("running", None)

            # Stop the sleeping run and run a passing script -> recovers to scheduled, error cleared.
            engine.stop()
            with writes.schedule_connection(_PARENT, write=True) as conn:
                _ = conn.execute(
                    "UPDATE schedules SET script_text = ? WHERE id = ?",
                    ("pass", row.id),
                )
            clock.at += timedelta(minutes=5)
            assert _wait_settled(engine, _PARENT, row.id) is RunState.SUCCEEDED
            recovered = asyncio.run(read_parent())
            assert (recovered[row.id].status, recovered[row.id].last_error) == ("scheduled", None)
    finally:
        engine.stop()


def test_running_oneshot_and_paused_scope_priority_and_hidden_worker(tmp_path: Path) -> None:
    writes, dbs, clock, engine, activity = _make_rig(tmp_path)
    try:
        with writes.changes.hear_commits(writes.node.host_db.parent):
            oneshot = engine.create(
                _HIDDEN,
                _script_schedule(
                    _HIDDEN,
                    "import time; time.sleep(60)",
                    name="oneshot",
                    trigger=_AT,
                    next_fire_at=_T0,
                    timeout_seconds=3600,
                ),
            )
            parent_running = engine.create(
                _PARENT,
                _script_schedule(
                    _PARENT,
                    "import time; time.sleep(60)",
                    name="parent-running",
                    trigger=_EVERY,
                    next_fire_at=_T0,
                    timeout_seconds=3600,
                ),
            )
            recurring = engine.create(
                _PARENT,
                _script_schedule(
                    _PARENT,
                    "raise SystemExit('old-err')",
                    name="recurring",
                    trigger=_EVERY,
                    next_fire_at=_T0 + timedelta(hours=1),
                ),
            )
            # Prime a persisted error on the parent's recurring schedule.
            with writes.schedule_connection(_PARENT, write=True) as conn:
                _ = conn.execute(
                    "UPDATE schedules SET last_error = ? WHERE id = ?",
                    ("old-err", recurring.id),
                )

            _ = engine.tick()
            # One-shot is now disabled in agent.db, yet still running in the engine.
            assert not engine.read(_HIDDEN, oneshot.id).enabled
            assert oneshot.id in engine.runtime_state(_HIDDEN).running_ids
            assert parent_running.id in engine.runtime_state(_PARENT).running_ids

            # Pause parent's scope during rescan -> non-running becomes paused, running stays running.
            dbs.broken_agents.add(_PARENT)
            clock.at += RESCAN
            _ = engine.tick()
            assert engine.runtime_state(_PARENT).paused is not None

            async def read_pass() -> tuple[dict[int, ActiveSchedule], dict[int, ActiveSchedule]]:
                data = await activity.read_roster_pass(
                    (_PARENT, _HIDDEN),
                    LiveOperations(stop=False),
                    select_listed=lambda _recs, _w: (_PARENT,),
                    select_roots=_no_roots,
                )
                parent_scheds = _active_by_id(data.agents[0].active_schedules)
                hidden_scheds = _active_by_id(
                    next(
                        (
                            obs.worker.active_schedules
                            for obs in (data.agents[0].worker_observations or ())
                            if obs.worker.agent == _HIDDEN
                        ),
                        None,
                    )
                )
                return parent_scheds, hidden_scheds

            parent_scheds, hidden_scheds = asyncio.run(read_pass())
            assert (
                parent_scheds[parent_running.id].status,
                parent_scheds[parent_running.id].last_error,
            ) == ("running", None)
            assert parent_scheds[recurring.id].status == "paused"
            assert "unreadable" in (parent_scheds[recurring.id].last_error or "")
            # Hidden worker running a disabled one-shot is still hydrated and shown as running.
            assert (hidden_scheds[oneshot.id].status, hidden_scheds[oneshot.id].last_error) == (
                "running",
                None,
            )

            # Recover parent's scope -> returns to error with original persisted last_error.
            dbs.broken_agents.discard(_PARENT)
            clock.at += RESCAN
            _ = engine.tick()
            assert engine.runtime_state(_PARENT).paused is None
            parent_after, _ = asyncio.run(read_pass())
            assert (parent_after[recurring.id].status, parent_after[recurring.id].last_error) == (
                "error",
                "old-err",
            )

            # Stop the running scripts -> disabled one-shot disappears; parent_running surfaces
            # the overrun recorded while it was still running.
            engine.stop()
            parent_done, hidden_after = asyncio.run(read_pass())
            assert oneshot.id not in hidden_after
            assert parent_done[parent_running.id].status == "error"
            assert (parent_done[parent_running.id].last_error or "").startswith("overrun")
    finally:
        engine.stop()


def test_warm_roster_cache_invalidates_via_on_change(tmp_path: Path) -> None:
    writes, _dbs, _clock, engine, activity = _make_rig(tmp_path)
    try:
        with writes.changes.hear_commits(writes.node.host_db.parent):
            row = engine.create(
                _PARENT,
                _script_schedule(
                    _PARENT,
                    "import time; time.sleep(60)",
                    next_fire_at=_T0 + timedelta(hours=1),
                ),
            )

            async def read_parent() -> dict[int, ActiveSchedule]:
                pass_data = await activity.read_roster_pass(
                    (_PARENT,),
                    LiveOperations(stop=False),
                    select_listed=lambda _recs, _w: (_PARENT,),
                    select_roots=_no_roots,
                )
                return _active_by_id(pass_data.agents[0].active_schedules)

            first = asyncio.run(read_parent())
            assert first[row.id].status == "scheduled"
            seq_before = writes.changes.seq

            # run_now changes only in-memory running_ids (no agent.db write); on_change bumps seq.
            _ = engine.run_now(_PARENT, row.id)
            assert writes.changes.schedule_runtime_seq > seq_before
            second = asyncio.run(read_parent())
            assert (second[row.id].status, second[row.id].last_error) == ("running", None)

            seq_running = writes.changes.seq
            engine.stop()
            assert writes.changes.schedule_runtime_seq > seq_running
            third = asyncio.run(read_parent())
            assert (third[row.id].status, third[row.id].last_error) == ("scheduled", None)
    finally:
        engine.stop()
