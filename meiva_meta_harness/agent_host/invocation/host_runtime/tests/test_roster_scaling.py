"""Tests for single-pass `read_roster`, versioned registry/shell caches, and PR #215 invariants."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from threading import Lock, get_ident
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveOperations, SetChatVisibility
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva.support.host_sdk import AllocateShellSession
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    roster_rows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import user_worker_identities
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_displays,
    birth_labels,
    write_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    write_chat_view,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner, read_roster_registry
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

_ROOT = UUID("0190d000-0000-7000-8000-000000000001")
_HIDDEN_IDLE_1 = UUID("0190d000-0000-7000-8000-000000000011")
_HIDDEN_IDLE_2 = UUID("0190d000-0000-7000-8000-000000000012")
_HIDDEN_ACTIVE = UUID("0190d000-0000-7000-8000-000000000013")
_HIDDEN_IDLE_LEAF = UUID("0190d000-0000-7000-8000-000000000014")
_REMOTE_PARENT = UUID("0190d000-0000-7000-8000-000000000099")
_REMOTE_HIDDEN_IDLE = UUID("0190d000-0000-7000-8000-000000000021")
_REMOTE_HIDDEN_ACTIVE = UUID("0190d000-0000-7000-8000-000000000022")
_EXTRA_WORKER = UUID("0190d000-0000-7000-8000-000000000031")
_BASE_TIME = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("roster reads must stay read-only")


async def _no_schedule(_agents: Sequence[UUID]) -> dict[UUID, tuple[()]]:
    return {}


def _agent_cfg(
    home: Path,
    agent: UUID,
    *,
    label: str,
    display_to_user: bool,
    parent: UUID | None = None,
    nested_under: UUID | None = None,
    runner: Runner = Runner.HOST,
) -> AgentConfig:
    return AgentConfig(
        agent=agent,
        harness=Harness.CLAUDE_CODE,
        runner=runner,
        workspace=home / "ws",
        label=label,
        display_to_user=display_to_user,
        parent=parent,
        nested_under=nested_under,
        activate=True,
    )


def _setup_host(
    tmp_path: Path,
    configs: tuple[AgentConfig, ...],
    *,
    running: set[UUID] | None = None,
    aliases: dict[UUID, int] | None = None,
    local_override: list[UUID] | None = None,
) -> tuple[
    HostRegistry,
    HostLocalWrites,
    HostShells,
    _FakeClock,
    UserActivity,
    HostLocalAPI,
    HostLocalAPI,
    dict[UUID, Harness],
]:
    home = tmp_path.resolve()
    state = home / "state"
    agents_dir = state / "agents"
    agents_dir.mkdir(parents=True)
    clock = _FakeClock(_BASE_TIME)
    registry = HostRegistry(home, darwin=False, now=clock)
    registry.seed(source_sha256="a" * 64)
    registry.load()

    agents: dict[UUID, Harness] = {}
    with registry.write() as conn:
        for cfg in configs:
            registry.register_in(conn, cfg)
            agents[cfg.agent] = cfg.harness
            db_dir = agents_dir / str(cfg.agent)
            db_dir.mkdir(parents=True, exist_ok=True)
            AGENT_DB.ensure(db_dir / "agent.db", darwin=False, timeout_s=5.0)

    node = HostLocalNode(
        agents_dir,
        state / "host.db",
        "cluster-test",
        frozenset({"host-a", "host-b"}),
        "host-a",
        False,
        5.0,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _p, _a: False, _NoWake())
    shells = HostShells(writes, home, clock)
    shells.open()

    worker_identities = user_worker_identities(registry, agents, lambda _entry: "model-x")
    running_set: set[UUID] = set() if running is None else running
    alias_map = {} if aliases is None else aliases

    activity = UserActivity(
        writes=writes,
        agents=agents,
        alias_for=alias_map.get,
        schedule_work=_no_schedule,
        models={},
        workers=worker_identities,
        shell_counts=shells.active_counts,
        shell_rows=shells.active_rows,
        birth_labels=birth_labels(registry.agents),
        birth_displays=birth_displays(registry.agents),
        running_turn_id=lambda agent: "turn-1" if agent in running_set else None,
    )

    def local_ids() -> tuple[UUID, ...]:
        return tuple(agents) if local_override is None else tuple(local_override)

    api_legacy = HostLocalAPI(
        writes=writes,
        apply=_unused_apply,
        local_agents=local_ids,
        activity=activity.read,
        activities=activity.read_many,
        records=activity.records_of,
        local_children=activity.children,
        workers=activity.workers,
        alias_for=activity.alias_for,
    )
    api_fast = HostLocalAPI(
        writes=writes,
        apply=_unused_apply,
        local_agents=local_ids,
        activity=activity.read,
        activities=activity.read_many,
        records=activity.records_of,
        local_children=activity.children,
        workers=activity.workers,
        alias_for=activity.alias_for,
        read_roster_pass=activity.read_roster_pass,
    )
    return registry, writes, shells, clock, activity, api_legacy, api_fast, agents


def _descendants(row: dict[str, object]) -> list[dict[str, object]]:
    return TypeAdapter(list[dict[str, object]]).validate_python(row["descendants"])


def _assert_unfocused_tree(rows: list[dict[str, object]]) -> None:
    by_id = {str(row["agent"]): row for row in rows}
    assert list(by_id) == [str(_ROOT)]
    root_row = by_id[str(_ROOT)]
    descendants = _descendants(root_row)
    descendant_ids = {str(item["agent"]) for item in descendants}
    assert descendant_ids == {
        str(_HIDDEN_IDLE_1),
        str(_HIDDEN_IDLE_2),
        str(_HIDDEN_ACTIVE),
    }
    assert str(_HIDDEN_IDLE_LEAF) not in descendant_ids
    assert all(item["active"] is True for item in descendants)
    assert root_row["active_descendants_count"] == len(descendants) == 3


def _assert_focused_hidden(rows: list[dict[str, object]]) -> None:
    by_id = {str(row["agent"]): row for row in rows}
    assert set(by_id) == {str(_ROOT), str(_HIDDEN_ACTIVE)}
    focused_ids = {str(item["agent"]) for item in _descendants(by_id[str(_ROOT)])}
    assert str(_HIDDEN_ACTIVE) not in focused_ids
    assert by_id[str(_HIDDEN_ACTIVE)]["working"] is True


async def test_single_pass_roster_matches_legacy_and_preserves_pr215_invariants(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True),
        _agent_cfg(home, _HIDDEN_IDLE_1, label="mid-1", display_to_user=False, parent=_ROOT),
        _agent_cfg(
            home, _HIDDEN_IDLE_2, label="mid-2", display_to_user=False, parent=_HIDDEN_IDLE_1
        ),
        _agent_cfg(
            home, _HIDDEN_ACTIVE, label="leaf-active", display_to_user=False, parent=_HIDDEN_IDLE_2
        ),
        _agent_cfg(home, _HIDDEN_IDLE_LEAF, label="leaf-idle", display_to_user=False, parent=_ROOT),
        _agent_cfg(
            home,
            _REMOTE_HIDDEN_IDLE,
            label="remote-idle",
            display_to_user=False,
            parent=_REMOTE_PARENT,
        ),
        _agent_cfg(
            home,
            _REMOTE_HIDDEN_ACTIVE,
            label="remote-active",
            display_to_user=False,
            parent=_REMOTE_PARENT,
        ),
    )
    running = {_HIDDEN_ACTIVE, _REMOTE_HIDDEN_ACTIVE}
    aliases = {
        _ROOT: 1,
        _HIDDEN_IDLE_1: 11,
        _HIDDEN_IDLE_2: 12,
        _HIDDEN_ACTIVE: 13,
        _HIDDEN_IDLE_LEAF: 14,
        _REMOTE_HIDDEN_IDLE: 21,
        _REMOTE_HIDDEN_ACTIVE: 22,
    }
    _, writes, _, _, _, api_legacy, api_fast, _ = _setup_host(
        tmp_path, configs, running=running, aliases=aliases
    )

    with writes.changes.hear_commits(writes.node.host_db.parent):
        snap_legacy, recs_legacy = await api_legacy.read_roster()
        snap_fast, recs_fast = await api_fast.read_roster()
        # Fast path omits idle hidden workers and their records while preserving wire output.
        assert roster_rows(None, (snap_fast,)) == roster_rows(None, (snap_legacy,))
        assert _HIDDEN_IDLE_LEAF not in recs_fast
        assert _REMOTE_HIDDEN_IDLE not in recs_fast
        assert _HIDDEN_IDLE_LEAF in recs_legacy
        assert {
            item.worker.agent for row in snap_fast.agents for item in row.worker_observations or ()
        } == {_HIDDEN_IDLE_1, _HIDDEN_IDLE_2, _HIDDEN_ACTIVE}
        assert {item.worker.agent for item in snap_fast.workers} == {_REMOTE_HIDDEN_ACTIVE}
        _assert_unfocused_tree(roster_rows(None, (snap_fast,)))

        focus = RosterFocus(agent=_HIDDEN_ACTIVE)
        snap_focus_legacy, _recs_focus_legacy = await api_legacy.read_roster(focus)
        snap_focus_fast, recs_focus_fast = await api_fast.read_roster(focus)
        assert roster_rows(focus, (snap_focus_fast,)) == roster_rows(focus, (snap_focus_legacy,))
        assert _HIDDEN_ACTIVE in recs_focus_fast
        assert _HIDDEN_IDLE_LEAF not in recs_focus_fast
        _assert_focused_hidden(roster_rows(focus, (snap_focus_fast,)))


async def test_caches_avoid_disk_reads_when_clean_and_invalidate_on_every_mutation(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True),
        _agent_cfg(home, _HIDDEN_IDLE_LEAF, label="worker-v1", display_to_user=False, parent=_ROOT),
    )
    running: set[UUID] = set()
    registry, writes, shells, _clock, _, _, api_fast, agents = _setup_host(
        tmp_path, configs, running=running
    )
    worker_db = writes.node.agent_state_dir / str(_HIDDEN_IDLE_LEAF) / "agent.db"

    with writes.changes.hear_commits(writes.node.host_db.parent):
        first_snap, first_recs = await api_fast.read_roster()
        assert [row.agent for row in first_snap.agents] == [_ROOT]
        # Untouched born-hidden idle workers stay closed on cold read_roster.
        assert _HIDDEN_IDLE_LEAF not in first_recs

        # Warm hit must not open host.db, shells.sqlite3, or agent.db.
        writes.node.host_db.chmod(0)
        shells.db_path.chmod(0)
        worker_db.chmod(0)
        try:
            warm_snap, warm_recs = await api_fast.read_roster()
        finally:
            writes.node.host_db.chmod(0o600)
            shells.db_path.chmod(0o600)
            worker_db.chmod(0o600)
        assert warm_snap == first_snap
        assert warm_recs == first_recs

        # Mutating dicts returned by read_registry must not poison the cached registry.
        hosted_copy, birth_copy, nested_copy = writes.read_registry()
        hosted_copy.clear()
        birth_copy.clear()
        nested_copy.clear()
        hosted_again, birth_again, _ = writes.read_registry()
        assert _ROOT in hosted_again
        assert birth_again[_HIDDEN_IDLE_LEAF] == _ROOT

        # Adding a new worker invalidates read_registry immediately.
        extra_cfg = _agent_cfg(home, _EXTRA_WORKER, label="extra", display_to_user=True)
        with registry.write() as conn:
            registry.register_in(conn, extra_cfg)
        agents[_EXTRA_WORKER] = Harness.CLAUDE_CODE
        extra_db = writes.node.agent_state_dir / str(_EXTRA_WORKER) / "agent.db"
        extra_db.parent.mkdir(parents=True, exist_ok=True)
        AGENT_DB.ensure(extra_db, darwin=False, timeout_s=5.0)
        snap_after_add, _ = await api_fast.read_roster()
        assert {row.agent for row in snap_after_add.agents} == {_ROOT, _EXTRA_WORKER}

        # Changing a worker's label invalidates only its cached AgentRecord, and while still idle
        # it remains pruned from worker_observations.
        with AGENT_DB.write(worker_db, darwin=False, timeout_s=5.0) as conn:
            _ = write_label(conn, "worker-renamed")
        snap_renamed, recs_renamed = await api_fast.read_roster()
        assert recs_renamed[_HIDDEN_IDLE_LEAF].label_or("worker-v1") == "worker-renamed"
        assert all(row.worker_observations is None for row in snap_renamed.agents)

        # Changing visibility promotes the hidden worker onto the roster immediately.
        with AGENT_DB.write(worker_db, darwin=False, timeout_s=5.0) as conn:
            _ = write_chat_view(
                conn,
                SetChatVisibility(action="set_chat_visibility", hidden=False),
                born_displayed=False,
            )
        snap_shown, _ = await api_fast.read_roster()
        assert _HIDDEN_IDLE_LEAF in {row.agent for row in snap_shown.agents}


async def test_shell_expiry_release_and_running_turn_update_immediately(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True),
        _agent_cfg(home, _HIDDEN_IDLE_LEAF, label="worker", display_to_user=False, parent=_ROOT),
    )
    running: set[UUID] = set()
    _, writes, shells, clock, _, _, api_fast, _ = _setup_host(tmp_path, configs, running=running)

    with writes.changes.hear_commits(writes.node.host_db.parent):
        allocated = shells.allocate(
            _ROOT,
            AllocateShellSession(cwd=str(home), ttl_seconds=60),
        )
        assert shells.active_counts((_ROOT,)) == {_ROOT: 1}
        snap_shell, _ = await api_fast.read_roster()
        root_with_shell = next(row for row in snap_shell.agents if row.agent == _ROOT)
        assert root_with_shell.active_shells_count == 1

        clock.current = _BASE_TIME + timedelta(seconds=61)
        assert shells.active_counts((_ROOT,)) == {}

        clock.current = _BASE_TIME + timedelta(seconds=10)
        assert shells.active_counts((_ROOT,)) == {_ROOT: 1}
        shells.release(_ROOT, allocated.session_id)
        assert shells.active_counts((_ROOT,)) == {}

        # Turning a worker active/idle via running_turn_id updates immediately without DB commits.
        running.add(_HIDDEN_IDLE_LEAF)
        snap_busy, _ = await api_fast.read_roster()
        root_busy = next(row for row in snap_busy.agents if row.agent == _ROOT)
        assert any(
            item.worker.agent == _HIDDEN_IDLE_LEAF and item.worker.working
            for item in root_busy.worker_observations or ()
        )
        running.remove(_HIDDEN_IDLE_LEAF)
        snap_idle, _ = await api_fast.read_roster()
        root_idle = next(row for row in snap_idle.agents if row.agent == _ROOT)
        assert all(
            item.worker.agent != _HIDDEN_IDLE_LEAF or not item.worker.working
            for item in root_idle.worker_observations or ()
        )


async def test_versioned_caches_bypass_when_unheard_or_outside_state_dir(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    configs = (_agent_cfg(home, _ROOT, label="root", display_to_user=True),)
    _, writes, shells, clock, _, _, _, _ = _setup_host(tmp_path, configs)

    # Without hear_commits, versions() returns None and caches are bypassed.
    assert writes.changes.versions([str(writes.node.host_db)]) == [None]
    _ = shells.allocate(_ROOT, AllocateShellSession(cwd=str(home), ttl_seconds=60))
    assert shells.active_counts((_ROOT,)) == {_ROOT: 1}

    # A HostShells store outside host_db.parent must never cache against Changes.
    other_home = tmp_path.resolve() / "other-home"
    other_shells = HostShells(writes, other_home, clock)
    other_shells.open()
    with writes.changes.hear_commits(writes.node.host_db.parent):
        assert other_shells.active_counts((_ROOT,)) == {}
        _ = other_shells.allocate(_ROOT, AllocateShellSession(cwd=str(other_home), ttl_seconds=60))
        assert other_shells.active_counts((_ROOT,)) == {_ROOT: 1}


async def test_read_roster_pass_fetches_worker_records_missing_from_local_agents(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True),
        _agent_cfg(home, _HIDDEN_ACTIVE, label="active", display_to_user=False, parent=_ROOT),
    )
    _, writes, _, _, _, _, api_fast, _ = _setup_host(
        tmp_path,
        configs,
        running={_HIDDEN_ACTIVE},
        local_override=[_ROOT],
    )
    with writes.changes.hear_commits(writes.node.host_db.parent):
        snap, recs = await api_fast.read_roster()
    assert _HIDDEN_ACTIVE in recs
    root_row = next(row for row in snap.agents if row.agent == _ROOT)
    obs = root_row.worker_observations or ()
    assert any(item.worker.agent == _HIDDEN_ACTIVE and item.worker.working for item in obs)


def test_read_roster_registry_decodes_fields_and_rejects_malformed_row(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True),
        _agent_cfg(
            home,
            _HIDDEN_IDLE_1,
            label="nested-worker",
            display_to_user=False,
            parent=_REMOTE_PARENT,
            nested_under=_ROOT,
        ),
    )
    _, writes, _, _, _, _, _, _ = _setup_host(tmp_path, configs)
    with HOST_DB.read(writes.node.host_db, timeout_s=5.0) as conn:
        hosted, birth, nested = read_roster_registry(conn)
    assert hosted[_ROOT].active is True
    assert birth[_HIDDEN_IDLE_1] == _REMOTE_PARENT
    assert nested[_HIDDEN_IDLE_1] == _ROOT

    with HOST_DB.write(writes.node.host_db, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = '{}' WHERE agent_uuid = ?",
            (str(_ROOT),),
        )
    with (
        HOST_DB.read(writes.node.host_db, timeout_s=5.0) as conn,
        pytest.raises(ValueError, match="malformed"),
    ):
        _ = read_roster_registry(conn)


async def test_skipped_hidden_worker_with_batched_schedule_work_hydrates_ancestors(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True),
        _agent_cfg(home, _HIDDEN_IDLE_1, label="mid-1", display_to_user=False, parent=_ROOT),
        _agent_cfg(
            home, _HIDDEN_IDLE_2, label="mid-2", display_to_user=False, parent=_HIDDEN_IDLE_1
        ),
        _agent_cfg(
            home, _HIDDEN_ACTIVE, label="leaf-sched", display_to_user=False, parent=_HIDDEN_IDLE_2
        ),
        _agent_cfg(home, _HIDDEN_IDLE_LEAF, label="leaf-idle", display_to_user=False, parent=_ROOT),
    )
    registry, writes, shells, _clock, _, _, _, agents = _setup_host(
        tmp_path,
        configs,
        aliases={_ROOT: 1, _HIDDEN_IDLE_1: 11, _HIDDEN_IDLE_2: 12, _HIDDEN_ACTIVE: 13},
    )
    calls: list[tuple[UUID, ...]] = []

    async def batched_schedule(
        batch: Sequence[UUID],
    ) -> Mapping[UUID, tuple[BackgroundItem, ...]]:
        calls.append(tuple(batch))
        if _HIDDEN_ACTIVE not in batch:
            return {}
        return {
            _HIDDEN_ACTIVE: (
                BackgroundItem(
                    BackgroundKind.SCHEDULE,
                    "Wake check",
                    item_id="sched-1",
                    until=(_BASE_TIME + timedelta(minutes=5)).timestamp(),
                ),
            )
        }

    workers = user_worker_identities(registry, agents, lambda _entry: "model-x")
    activity = UserActivity(
        writes=writes,
        agents=agents,
        alias_for={_ROOT: 1, _HIDDEN_IDLE_1: 11, _HIDDEN_IDLE_2: 12, _HIDDEN_ACTIVE: 13}.get,
        schedule_work=batched_schedule,
        models={},
        workers=workers,
        shell_counts=shells.active_counts,
        shell_rows=shells.active_rows,
        birth_labels=birth_labels(registry.agents),
        birth_displays=birth_displays(registry.agents),
        running_turn_id=lambda _agent: None,
    )
    api = HostLocalAPI(
        writes=writes,
        apply=_unused_apply,
        local_agents=lambda: tuple(agents),
        activity=activity.read,
        activities=activity.read_many,
        records=activity.records_of,
        local_children=activity.children,
        workers=activity.workers,
        alias_for=activity.alias_for,
        read_roster_pass=activity.read_roster_pass,
    )
    with writes.changes.hear_commits(writes.node.host_db.parent):
        snap, recs = await api.read_roster()
    assert len(calls) == 1
    assert _HIDDEN_ACTIVE in recs
    assert _HIDDEN_IDLE_1 in recs
    assert _HIDDEN_IDLE_2 in recs
    assert _HIDDEN_IDLE_LEAF not in recs
    _assert_unfocused_tree(roster_rows(None, (snap,)))


def _setup_bridge_host(
    tmp_path: Path,
    configs: tuple[AgentConfig, ...],
    *,
    attached: set[UUID],
    bindings: dict[UUID, bool],
    aliases: dict[UUID, int],
    calls: list[UUID],
    loop_thread: int,
) -> tuple[HostLocalWrites, UserActivity, HostLocalAPI]:
    registry, writes, shells, _clock, _, _, _, agents = _setup_host(tmp_path, configs)

    def read_attached(agent: UUID, _conn: Connection, _runner: Runner) -> AttachedRunStatus | None:
        return "running" if agent in attached else None

    def has_bridge_binding(agent: UUID) -> bool:
        assert get_ident() != loop_thread, "has_bridge_binding ran on the event loop thread"
        calls.append(agent)
        return bindings[agent]

    activity = UserActivity(
        writes=writes,
        agents=agents,
        alias_for=aliases.get,
        schedule_work=_no_schedule,
        models={},
        workers=user_worker_identities(registry, agents, lambda _entry: "model-x"),
        shell_counts=shells.active_counts,
        shell_rows=shells.active_rows,
        birth_labels=birth_labels(registry.agents),
        birth_displays=birth_displays(registry.agents),
        read_attached_in_conn=read_attached,
        has_bridge_binding=has_bridge_binding,
        running_turn_id=lambda _agent: None,
    )
    api = HostLocalAPI(
        writes=writes,
        apply=_unused_apply,
        local_agents=lambda: tuple(agents),
        activity=activity.read,
        activities=activity.read_many,
        records=activity.records_of,
        local_children=activity.children,
        workers=activity.workers,
        alias_for=activity.alias_for,
        read_roster_pass=activity.read_roster_pass,
    )
    return writes, activity, api


async def _assert_direct_reads_off_loop(activity: UserActivity, calls: list[UUID]) -> None:
    calls.clear()
    rows = await activity.read_many(
        (_ROOT,), LiveOperations(stop=True), include_schedules=True, include_workers=True
    )
    assert len(rows) == 1
    assert calls
    calls.clear()
    observed = await activity.children(_ROOT, _REMOTE_PARENT)
    assert {item.worker.agent for item in observed} == {
        _HIDDEN_ACTIVE,
        _HIDDEN_IDLE_LEAF,
        _REMOTE_HIDDEN_ACTIVE,
    }
    assert calls


async def test_attached_bridge_binding_checks_always_run_off_event_loop(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (
        _agent_cfg(home, _ROOT, label="root", display_to_user=True, runner=Runner.BRIDGE),
        _agent_cfg(
            home,
            _HIDDEN_ACTIVE,
            label="worker",
            display_to_user=False,
            parent=_ROOT,
            runner=Runner.BRIDGE,
        ),
        _agent_cfg(
            home,
            _REMOTE_HIDDEN_ACTIVE,
            label="remote-worker",
            display_to_user=False,
            parent=_REMOTE_PARENT,
            runner=Runner.BRIDGE,
        ),
        _agent_cfg(home, _HIDDEN_IDLE_LEAF, label="idle", display_to_user=False, parent=_ROOT),
    )
    attached = {_ROOT, _HIDDEN_ACTIVE, _REMOTE_HIDDEN_ACTIVE}
    bindings = dict.fromkeys(attached, True)
    calls: list[UUID] = []
    writes, activity, api = _setup_bridge_host(
        tmp_path,
        configs,
        attached=attached,
        bindings=bindings,
        aliases={_ROOT: 1, _HIDDEN_ACTIVE: 11, _REMOTE_HIDDEN_ACTIVE: 21},
        calls=calls,
        loop_thread=get_ident(),
    )
    with writes.changes.hear_commits(writes.node.host_db.parent):
        # Cold pass: each attached Agent is checked exactly once, off-loop.
        cold_snap, _ = await api.read_roster()
        assert sorted(calls) == sorted(attached)
        cold_root = cold_snap.agents[0]
        assert cold_root.working is True and cold_root.liveness is None
        assert {item.worker.agent for item in cold_root.worker_observations or ()} == {
            _HIDDEN_ACTIVE
        }
        assert {item.worker.agent for item in cold_snap.workers} == {_REMOTE_HIDDEN_ACTIVE}

        # Warm hit: still checks binding state off-loop without mutating the cached snapshot.
        calls.clear()
        warm_snap, _ = await api.read_roster()
        assert sorted(calls) == sorted(attached)
        assert warm_snap == cold_snap

        # Flipping a visible Agent's binding invalidates the warm pass immediately.
        calls.clear()
        bindings[_ROOT] = False
        unavail_snap, _ = await api.read_roster()
        assert calls
        assert unavail_snap.agents[0].liveness == "unavailable"
        assert unavail_snap.agents[0].working is False

        # Re-prime warm cache, then flip a hidden active worker's binding.
        bindings[_ROOT] = True
        _, _ = await api.read_roster()
        calls.clear()
        bindings[_HIDDEN_ACTIVE] = False
        worker_down_snap, _ = await api.read_roster()
        assert calls
        assert worker_down_snap.agents[0].worker_observations is None

        await _assert_direct_reads_off_loop(activity, calls)


async def test_warm_roster_skips_bridge_binding_checks_without_attached_agents(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    configs = (_agent_cfg(home, _ROOT, label="root", display_to_user=True),)
    calls: list[UUID] = []
    writes, _, api = _setup_bridge_host(
        tmp_path,
        configs,
        attached=set(),
        bindings={},
        aliases={_ROOT: 1},
        calls=calls,
        loop_thread=get_ident(),
    )
    with writes.changes.hear_commits(writes.node.host_db.parent):
        first, _ = await api.read_roster()
        second, _ = await api.read_roster()
    assert first == second
    assert calls == []
