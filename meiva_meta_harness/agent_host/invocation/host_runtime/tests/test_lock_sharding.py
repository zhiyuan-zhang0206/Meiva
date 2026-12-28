"""Concurrency, lock-hierarchy, write-pool, and cold roster-flag durability tests."""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event, Thread
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.live_chat import SetChatVisibility
from base.clock import SYSTEM_TIMERS, Deadline
from base.db.sqlite.commit_signal import on_commit
from base.db.sqlite.schema import SqliteWritePool
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_local import (
    AgentLocks,
    CommitGate,
    HostLocalBoot,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import user_worker_identities
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_displays,
    birth_labels,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    write_chat_view,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.domain.inbox.host_write import (
    AgentMovingError,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_BASE_TIME = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("read-only test")


async def _no_schedule(_agents: Sequence[UUID]) -> dict[UUID, tuple[()]]:
    return {}


def _open_fd_count_under(root: Path) -> int:
    prefix = f"{root.resolve()}{os.sep}"
    proc_fd = Path("/proc/self/fd")
    if proc_fd.is_dir():
        count = 0
        for entry in proc_fd.iterdir():
            try:
                target = str(entry.readlink())
            except OSError:
                continue
            if target.startswith(prefix):
                count += 1
        return count
    f_getpath = getattr(fcntl, "F_GETPATH", None)
    if not isinstance(f_getpath, int):
        raise TypeError("platform exposes no open-FD path inspection")
    count = 0
    for entry in Path("/dev/fd").iterdir():
        try:
            raw = fcntl.fcntl(int(entry.name), f_getpath, bytes(1024))
        except (OSError, ValueError):
            continue
        target = raw.split(b"\0", 1)[0].decode("utf-8", errors="surrogateescape")
        if target.startswith(prefix):
            count += 1
    return count


def _uid(idx: int) -> UUID:
    return UUID(int=0x0192_A000_0000_7000_8000_0000_0000_0000 + idx)


def test_commit_gate_allows_concurrent_shared_and_blocks_exclusive() -> None:
    gate = CommitGate()
    barrier = Barrier(4, timeout=5.0)

    def shared_worker() -> None:
        with gate.shared():
            _ = barrier.wait()

    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(shared_worker) for _ in range(4)]
        for fut in futures:
            fut.result()

    entered = Event()
    release = Event()
    blocked_shared = Event()

    def writer() -> None:
        with gate:
            entered.set()
            assert release.wait(timeout=5.0)

    def late_reader() -> None:
        assert entered.wait(timeout=5.0)
        with gate.shared():
            blocked_shared.set()

    tw = Thread(target=writer)
    tr = Thread(target=late_reader)
    tw.start()
    tr.start()
    assert entered.wait(timeout=5.0)
    assert not blocked_shared.wait(timeout=0.05)
    release.set()
    tw.join(timeout=5.0)
    tr.join(timeout=5.0)
    assert blocked_shared.is_set()


def test_agent_locks_parallelize_distinct_agents_and_evict_cleanly() -> None:
    locks = AgentLocks()
    barrier = Barrier(4, timeout=5.0)

    def worker(idx: int) -> None:
        with locks.hold(_uid(idx)):
            _ = barrier.wait()

    with ThreadPoolExecutor(4) as pool:
        for fut in [pool.submit(worker, i) for i in range(4)]:
            fut.result()

    with pytest.raises(RuntimeError, match="boom"), locks.hold(_uid(99)):
        raise RuntimeError("boom")

    assert locks._entries == {}


def test_sqlite_write_pool_lru_rollback_inode_and_commit_signals(tmp_path: Path) -> None:
    pool = SqliteWritePool(AGENT_DB, max_connections=2)
    dbs = [tmp_path / f"a{i}.db" for i in range(3)]
    for db in dbs:
        AGENT_DB.ensure(db, darwin=False, timeout_s=5.0)

    signals: list[Path] = []
    with on_commit(signals.append):
        with pool.write(dbs[0], darwin=False, timeout_s=5.0) as conn:
            _ = conn.execute("INSERT INTO user_agent_label (singleton, label) VALUES (1, 'v1')")
        assert signals == [dbs[0]]
        signals.clear()

        # No-op write must not emit commit signal on a reused pooled connection.
        with pool.write(dbs[0], darwin=False, timeout_s=5.0) as conn:
            _ = object_of(conn.execute("SELECT 1").fetchone)
        assert signals == []

        # Rolled-back write must not emit commit signal or leave connection cached.
        with (
            pytest.raises(ValueError, match="abort"),
            pool.write(dbs[0], darwin=False, timeout_s=5.0) as conn,
        ):
            _ = conn.execute("UPDATE user_agent_label SET label = 'bad'")
            raise ValueError("abort")
        assert signals == []
        assert dbs[0] not in pool._idle

        with pool.write(dbs[0], darwin=False, timeout_s=5.0) as conn:
            assert conn.execute("SELECT label FROM user_agent_label").fetchone() == ("v1",)

        # Fill past max_connections=2: oldest idle db is evicted cleanly.
        for db in (dbs[1], dbs[2]):
            with pool.write(db, darwin=False, timeout_s=5.0):
                pass
        assert len(pool._idle) == 2
        assert dbs[0] not in pool._idle

        # Replacing file inode invalidates the pooled connection transparently.
        replacement = tmp_path / "replacement.db"
        AGENT_DB.ensure(replacement, darwin=False, timeout_s=5.0)
        with AGENT_DB.write(replacement, darwin=False, timeout_s=5.0) as conn:
            _ = conn.execute("INSERT INTO user_agent_label (singleton, label) VALUES (1, 'new')")
        _ = replacement.replace(dbs[2])
        with pool.write(dbs[2], darwin=False, timeout_s=5.0) as conn:
            assert conn.execute("SELECT label FROM user_agent_label").fetchone() == ("new",)
    pool.close()
    assert len(pool._idle) == 0


def _build_host(
    home: Path, configs: tuple[AgentConfig, ...]
) -> tuple[HostRegistry, HostLocalWrites, dict[UUID, Harness]]:
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    registry = HostRegistry(home, darwin=False, now=lambda: _BASE_TIME)
    if not (home / "state" / "host.db").exists():
        registry.seed(source_sha256="d" * 64)
    registry.load()
    agents: dict[UUID, Harness] = {}
    with registry.write() as conn:
        for cfg in configs:
            if cfg.agent not in registry.agents:
                registry.register_in(conn, cfg)
            agents[cfg.agent] = cfg.harness
            db_path = agents_dir / str(cfg.agent) / "agent.db"
            if not db_path.exists():
                db_path.parent.mkdir(parents=True, exist_ok=True)
                AGENT_DB.ensure(db_path, darwin=False, timeout_s=5.0)
    node = HostLocalNode(
        agents_dir,
        home / "state" / "host.db",
        "stress",
        frozenset({"node-a"}),
        "node-a",
        False,
        5.0,
        CommitGate(),
    )
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    return registry, writes, agents


def test_concurrent_accept_pause_and_exclusive_barrier_have_no_busy_or_deadlock(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    uids = [_uid(i + 1) for i in range(20)]
    configs = tuple(
        AgentConfig(
            agent=uid,
            harness=Harness.CODEX,
            runner=Runner.HOST,
            workspace=home / "ws",
            label=f"a-{i}",
            display_to_user=True,
            activate=True,
        )
        for i, uid in enumerate(uids)
    )
    _, writes, _ = _build_host(home, configs)
    with closing(writes):
        moving_target = uids[-1]

        def send(idx: int) -> bool:
            target = uids[idx % len(uids)]
            sender = uids[(idx + 1) % len(uids)]
            req = InboundRequest(
                target,
                OriginPrincipal(f"agent:{sender}"),
                OperationKey(f"stress-{idx}"),
                InboxKind.PEER,
                f"body-{idx}",
            )
            try:
                return writes.accept(req).inserted
            except AgentMovingError:
                return False

        def barrier_ops() -> None:
            for _ in range(5):
                with writes.node.commit_gate:
                    pass

        with ThreadPoolExecutor(16) as pool:
            send_futs = [pool.submit(send, i) for i in range(120)]
            pause_fut = pool.submit(writes.pause, moving_target)
            barrier_fut = pool.submit(barrier_ops)
            inserted = sum(1 for fut in send_futs if fut.result())
            pause_fut.result()
            barrier_fut.result()

        with pytest.raises(AgentMovingError):
            _ = writes.accept(
                InboundRequest(
                    moving_target,
                    OriginPrincipal(f"agent:{uids[0]}"),
                    OperationKey("after-pause"),
                    InboxKind.PEER,
                    "late",
                )
            )
        total_rows = 0
        for uid in uids:
            with writes.read_agent(uid) as conn:
                match object_of(conn.execute("SELECT COUNT(*) FROM host_inbox").fetchone):
                    case (int() as count,):
                        total_rows += count
                    case other:
                        raise AssertionError(f"unexpected count row: {other!r}")
        assert total_rows == inserted


async def test_hidden_worker_shown_flag_survives_cold_restart_without_hear_commits(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    root_id, hidden_shown, hidden_idle = _uid(1), _uid(2), _uid(3)
    configs = (
        AgentConfig(
            agent=root_id,
            harness=Harness.CODEX,
            runner=Runner.HOST,
            workspace=home / "ws",
            label="root",
            display_to_user=True,
            activate=True,
        ),
        AgentConfig(
            agent=hidden_shown,
            harness=Harness.CODEX,
            runner=Runner.HOST,
            workspace=home / "ws",
            label="shown-worker",
            display_to_user=False,
            parent=root_id,
            activate=True,
        ),
        AgentConfig(
            agent=hidden_idle,
            harness=Harness.CODEX,
            runner=Runner.HOST,
            workspace=home / "ws",
            label="idle-worker",
            display_to_user=False,
            parent=root_id,
            activate=True,
        ),
    )
    _, writes_1, _ = _build_host(home, configs)
    with closing(writes_1), writes_1.local_turn_transaction(hidden_shown, write=True) as (conn, _):
        _ = write_chat_view(
            conn,
            SetChatVisibility(action="set_chat_visibility", hidden=False),
            born_displayed=False,
        )

    # Fresh HostLocalWrites simulates cold restart with empty caches and no hear_commits.
    registry_2, writes_2, agents_2 = _build_host(home, configs)
    with closing(writes_2):
        workers = user_worker_identities(registry_2, agents_2, lambda _e: "m")
        activity = UserActivity(
            writes=writes_2,
            agents=agents_2,
            alias_for=lambda _a: None,
            schedule_work=_no_schedule,
            models={},
            workers=workers,
            birth_labels=birth_labels(registry_2.agents),
            birth_displays=birth_displays(registry_2.agents),
            running_turn_id=lambda _a: None,
        )
        api = HostLocalAPI(
            writes=writes_2,
            apply=_unused_apply,
            local_agents=lambda: tuple(agents_2),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
            workers=activity.workers,
            read_roster_pass=activity.read_roster_pass,
        )
        snap, recs = await api.read_roster()
        assert {row.agent for row in snap.agents} == {root_id, hidden_shown}
        assert hidden_idle not in recs

        # Hiding again clears the sparse host.db flag across another cold restart.
        with writes_2.local_turn_transaction(hidden_shown, write=True) as (conn, _):
            _ = write_chat_view(
                conn,
                SetChatVisibility(action="set_chat_visibility", hidden=True),
                born_displayed=False,
            )
    _, writes_3, agents_3 = _build_host(home, configs)
    with closing(writes_3):
        _, _, _, flags = writes_3.read_registry_with_flags()
        assert hidden_shown not in flags
        assert hidden_shown in agents_3


async def test_lane_records_orders_same_agent_and_shards_distinct_agents(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    a, b = _uid(1), _uid(2)
    configs = tuple(
        AgentConfig(
            agent=uid,
            harness=Harness.CODEX,
            runner=Runner.HOST,
            workspace=home / "ws",
            label=f"lane-{i}",
            display_to_user=True,
            activate=True,
        )
        for i, uid in enumerate((a, b))
    )
    _, writes, _ = _build_host(home, configs)
    with closing(writes):
        records = LaneRecords(writes, lambda: _BASE_TIME)
        order: list[int] = []
        # Distinct shard indices for consecutive UUID ints.
        assert records._shard(a) != records._shard(b)

        async def append_seq(seq: int) -> None:
            _ = await records._write(a, lambda _conn: order.append(seq))

        _ = await asyncio.gather(*(append_seq(i) for i in range(10)))
        assert order == list(range(10))


def test_sqlite_write_pool_max_connections_validation_and_wiring(tmp_path: Path) -> None:
    for bad in (0, -4):
        with pytest.raises(ValueError, match="max_connections"):
            _ = SqliteWritePool(AGENT_DB, max_connections=bad)
        with pytest.raises(ValueError, match="write_pool_max_connections"):
            _ = HostLocalNode(
                tmp_path,
                tmp_path / "host.db",
                "cfg",
                frozenset({"node-a"}),
                "node-a",
                False,
                5.0,
                CommitGate(),
                write_pool_max_connections=bad,
            )
        with pytest.raises(ValueError, match="write_pool_max_connections"):
            _ = HostLocalBoot(
                "cfg",
                frozenset({"node-a"}),
                5.0,
                lambda _p, _a: True,
                _NoWake(),
                lambda _w: {},
                write_pool_max_connections=bad,
            )

    node = HostLocalNode(
        tmp_path,
        tmp_path / "host.db",
        "cfg",
        frozenset({"node-a"}),
        "node-a",
        False,
        5.0,
        CommitGate(),
        write_pool_max_connections=4,
    )
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    with closing(writes):
        assert writes._agent_write_pool._max_connections == 4

    default_node = HostLocalNode(
        tmp_path,
        tmp_path / "host.db",
        "cfg",
        frozenset({"node-a"}),
        "node-a",
        False,
        5.0,
        CommitGate(),
    )
    default_writes = HostLocalWrites(default_node, lambda _p, _a: True, _NoWake())
    with closing(default_writes):
        assert default_writes._agent_write_pool._max_connections == 256


# meiva:note
# Listing the open files and reading their paths takes many system calls. Files that other threads
# close and open in between are both counted. So the files are counted only while 8 threads, all the
# pool lets in, wait inside their transactions: then nothing opens or closes.
def test_sqlite_write_pool_bounds_fds_under_40_concurrent_agents_and_zero_leak_on_close(
    tmp_path: Path,
) -> None:
    pool = SqliteWritePool(AGENT_DB, max_connections=8)
    dbs = [tmp_path / f"agent-{i}.db" for i in range(40)]
    for db in dbs:
        AGENT_DB.ensure(db, darwin=False, timeout_s=5.0)

    db_fds: list[int] = []
    next_round = Barrier(40, timeout=60.0)
    all_writing = Barrier(
        8, action=lambda: db_fds.append(_open_fd_count_under(tmp_path)), timeout=60.0
    )

    def write_agent(idx: int) -> None:
        for seq in range(3):
            _ = next_round.wait()
            with pool.write(dbs[idx], darwin=False, timeout_s=5.0) as conn:
                _ = conn.execute(
                    "INSERT OR REPLACE INTO user_agent_label (singleton, label) VALUES (1, ?)",
                    (f"{idx}-{seq}",),
                )
                _ = all_writing.wait()

    try:
        with ThreadPoolExecutor(40) as executor:
            for fut in [executor.submit(write_agent, i) for i in range(40)]:
                fut.result()
        # Each SQLite WAL handle holds 3 FDs (.db, -wal, -shm); 3 rounds of 40 writes, 8 at a time.
        assert db_fds == [8 * 3] * 15
        assert len(pool._idle) == 8
    finally:
        pool.close()
    assert len(pool._idle) == 0
    assert pool._checked_out == 0
    assert pool._closing_slots == 0
    assert pool._closing_paths == {}
    assert _open_fd_count_under(tmp_path) == 0


def test_sqlite_write_pool_closes_the_evicted_database_before_it_opens_the_next(
    tmp_path: Path,
) -> None:
    pool = SqliteWritePool(AGENT_DB, max_connections=1)
    evicted, locked = tmp_path / "evicted" / "agent.db", tmp_path / "locked" / "agent.db"
    for db in (evicted, locked):
        db.parent.mkdir()
        AGENT_DB.ensure(db, darwin=False, timeout_s=5.0)

    def write(db: Path) -> None:
        with pool.write(db, darwin=False, timeout_s=60.0):
            pass

    write(evicted)
    assert _open_fd_count_under(evicted.parent) == 3
    with ThreadPoolExecutor(1) as executor:
        with closing(sqlite3.connect(locked, autocommit=True)) as holder:
            _ = holder.execute("PRAGMA locking_mode=EXCLUSIVE")
            _ = holder.execute("BEGIN EXCLUSIVE")
            opening = executor.submit(write, locked)
            deadline = Deadline.after(SYSTEM_TIMERS, 30.0)
            while _open_fd_count_under(evicted.parent) and deadline.left() is not None:
                time.sleep(0.01)
            assert _open_fd_count_under(evicted.parent) == 0
            assert not opening.done()
        opening.result()
    pool.close()
    assert _open_fd_count_under(tmp_path) == 0


def test_sqlite_write_pool_waits_for_closing_path_and_closing_slots(
    tmp_path: Path,
) -> None:
    pool = SqliteWritePool(AGENT_DB, max_connections=2)
    db_a, db_b = tmp_path / "a.db", tmp_path / "b.db"
    for db in (db_a, db_b):
        AGENT_DB.ensure(db, darwin=False, timeout_s=5.0)
    reopened_a = Event()
    opened_b = Event()

    # Hold db_a as closing and reserve the remaining slot via _closing_slots to verify that
    # neither reopening db_a nor opening db_b proceeds before close completes.
    with pool._cond:
        pool._mark_closing_locked(db_a)
        pool._closing_slots = 2

    def open_a() -> None:
        with pool.write(db_a, darwin=False, timeout_s=5.0):
            reopened_a.set()

    def open_b() -> None:
        with pool.write(db_b, darwin=False, timeout_s=5.0):
            opened_b.set()

    t_a, t_b = Thread(target=open_a), Thread(target=open_b)
    t_a.start()
    t_b.start()
    try:
        assert not reopened_a.wait(timeout=0.05)
        assert not opened_b.wait(timeout=0.05)
        pool._finish_closing([], release_slots=1)
        assert not reopened_a.wait(timeout=0.05)
        assert opened_b.wait(timeout=5.0)
        pool._finish_closing([db_a], release_slots=1)
        assert reopened_a.wait(timeout=5.0)
        t_a.join(timeout=5.0)
        t_b.join(timeout=5.0)
        assert _open_fd_count_under(tmp_path) <= 2 * 3
    finally:
        pool.close()
    assert pool._closing_slots == 0
    assert pool._closing_paths == {}
    assert _open_fd_count_under(tmp_path) == 0


def test_host_local_writes_low_pool_limit_has_no_busy_or_fd_leak(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    uids = [_uid(i + 1) for i in range(20)]
    configs = tuple(
        AgentConfig(
            agent=uid,
            harness=Harness.CODEX,
            runner=Runner.HOST,
            workspace=home / "ws",
            label=f"low-{i}",
            display_to_user=True,
            activate=True,
        )
        for i, uid in enumerate(uids)
    )
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    registry = HostRegistry(home, darwin=False, now=lambda: _BASE_TIME)
    registry.seed(source_sha256="e" * 64)
    registry.load()
    with registry.write() as conn:
        for cfg in configs:
            registry.register_in(conn, cfg)
            db_path = agents_dir / str(cfg.agent) / "agent.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            AGENT_DB.ensure(db_path, darwin=False, timeout_s=5.0)
    node = HostLocalNode(
        agents_dir,
        home / "state" / "host.db",
        "low-limit",
        frozenset({"node-a"}),
        "node-a",
        False,
        5.0,
        CommitGate(),
        write_pool_max_connections=4,
    )
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    try:

        def send(idx: int) -> bool:
            req = InboundRequest(
                uids[idx % len(uids)],
                OriginPrincipal(f"agent:{uids[(idx + 1) % len(uids)]}"),
                OperationKey(f"low-{idx}"),
                InboxKind.PEER,
                f"body-{idx}",
            )
            return writes.accept(req).inserted

        with ThreadPoolExecutor(16) as executor:
            inserted = sum(
                1 for fut in [executor.submit(send, i) for i in range(80)] if fut.result()
            )
        assert inserted == 80
        assert len(writes._agent_write_pool._idle) == 4
    finally:
        writes.close()
    assert _open_fd_count_under(home) == 0
