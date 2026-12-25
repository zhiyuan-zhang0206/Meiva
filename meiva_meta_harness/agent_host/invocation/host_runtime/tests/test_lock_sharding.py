"""Concurrency, lock-hierarchy, write-pool, and cold roster-flag durability tests."""

from __future__ import annotations

import asyncio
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
from base.db.sqlite.commit_signal import on_commit
from base.db.sqlite.schema import SqliteWritePool
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_local import (
    AgentLocks,
    CommitGate,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import user_worker_identities
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.lane_records import LaneRecords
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


async def _no_schedule(_agent: UUID) -> tuple[()]:
    return ()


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
