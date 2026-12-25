"""Deterministic structural budget gates that run in PR CI without wall-clock flakiness.

Covers:
1. Roster scalability (N=50 vs N=1,000, mostly hidden historical workers): warm-cache
   `read_roster` opens zero `agent.db` files and `host.db` reads are O(1), and visible
   roster payload size does not grow with hidden historical worker count.
2. Transcript `Projector` bounded memory: `memory_sizes()` stays strictly within its
   configured constant limits after saturating every bounded container.
   (`DescendantTranscriptTracker` settled-descendant memory slope lives in
   `meiva_meta_harness/external_bridge/tests/test_antigravity_liveness.py` to keep
   `agent_host` free of `external_bridge` imports under `meizel` layering.)
3. Desktop MCP stdio wrapper cold-start RSS & heavy-import guard in isolated subprocesses.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.lm.harness.session.transcript.entries import (
    Anomaly,
    AnomalyKind,
    HumanInput,
    Order,
    ToolCall,
    ToolResult,
    TurnEnd,
)
from base.lm.harness.session.transcript.projection import (
    CALLS_LIMIT,
    REPORTED_LIMIT,
    SEEN_LIMIT,
    TURNS_LIMIT,
    Projector,
)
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
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_BASE_TIME = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_VISIBLE_COUNT = 5
# Generous cross-platform cap (bare CPython 3.12 on macOS arm64 is ~15 MB; slim wrappers are ~26 MB;
# pre-PR #221 wrappers were 65-74 MB).
_WRAPPER_RSS_BUDGET_MB = 80.0


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("roster reads must stay read-only")


async def _no_schedule(_agent: UUID) -> tuple[()]:
    return ()


def _make_agent_uuid(index: int) -> UUID:
    return UUID(int=0x0190_D000_0000_7000_8000_0000_0000_0000 + index)


def _setup_synthetic_roster_host(
    root: Path,
    total_agents: int,
    visible_agents: int,
) -> tuple[HostLocalWrites, HostLocalAPI]:
    home = root.resolve()
    state = home / "state"
    agents_dir = state / "agents"
    agents_dir.mkdir(parents=True)
    registry = HostRegistry(home, darwin=False, now=lambda: _BASE_TIME)
    registry.seed(source_sha256="b" * 64)
    registry.load()

    agents: dict[UUID, Harness] = {}
    root_uuids = [_make_agent_uuid(i + 1) for i in range(visible_agents)]
    with registry.write() as conn:
        for idx in range(total_agents):
            uid = _make_agent_uuid(idx + 1)
            is_visible = idx < visible_agents
            parent = None if is_visible else root_uuids[idx % visible_agents]
            cfg = AgentConfig(
                agent=uid,
                harness=Harness.CLAUDE_CODE,
                runner=Runner.HOST,
                workspace=home / "ws",
                label=f"agent-{idx}",
                display_to_user=is_visible,
                parent=parent,
                activate=True,
            )
            registry.register_in(conn, cfg)
            agents[uid] = cfg.harness
            db_dir = agents_dir / str(uid)
            db_dir.mkdir(parents=True, exist_ok=True)
            AGENT_DB.ensure(db_dir / "agent.db", darwin=False, timeout_s=5.0)

    node = HostLocalNode(
        agents_dir,
        state / "host.db",
        "budget-test",
        frozenset({"host-a"}),
        "host-a",
        False,
        5.0,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _p, _a: False, _NoWake())
    shells = HostShells(writes, home, lambda: _BASE_TIME)
    shells.open()
    workers = user_worker_identities(registry, agents, lambda _entry: "model-x")
    activity = UserActivity(
        writes=writes,
        agents=agents,
        alias_for=lambda _agent: None,
        schedule_work=_no_schedule,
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
    return writes, api


_ACTIVE_OPEN_COUNTERS: list[dict[str, int]] = []
_SQLITE_OBSERVER_READY: list[bool] = []


def _sqlite_audit_hook(event: str, args: tuple[object, ...]) -> None:
    if event != "sqlite3.connect" or not _ACTIVE_OPEN_COUNTERS or not args:
        return
    target = str(args[0])
    key = (
        "host_db"
        if "host.db" in target
        else "agent_db"
        if "agent.db" in target
        else "shells_db"
        if "shells.sqlite3" in target
        else None
    )
    if key is None:
        return
    for counter in _ACTIVE_OPEN_COUNTERS:
        counter[key] += 1


@contextmanager
def _count_sqlite_opens() -> Generator[dict[str, int]]:
    if not _SQLITE_OBSERVER_READY:
        sys.addaudithook(_sqlite_audit_hook)
        _SQLITE_OBSERVER_READY.append(True)
    counts = {"host_db": 0, "agent_db": 0, "shells_db": 0}
    _ACTIVE_OPEN_COUNTERS.append(counts)
    try:
        yield counts
    finally:
        _ACTIVE_OPEN_COUNTERS.remove(counts)


async def test_roster_scalability_budget_across_hidden_workers(tmp_path: Path) -> None:
    """Budget 1: cold/warm read_roster opens O(visible) agent.db files, host.db is O(1),
    and wire + internal snapshot + record bytes do not grow with idle hidden workers."""
    results: dict[int, tuple[int, int, int, int, int, int, int]] = {}
    for total in (50, 1_000):
        writes, api = _setup_synthetic_roster_host(tmp_path / f"n-{total}", total, _VISIBLE_COUNT)
        with (
            writes.changes.hear_commits(writes.node.host_db.parent),
            _count_sqlite_opens() as counts,
        ):
            cold_snap, cold_recs = await api.read_roster()
            cold_host_opens = counts["host_db"]
            cold_agent_opens = counts["agent_db"]
            counts["host_db"] = 0
            counts["agent_db"] = 0
            counts["shells_db"] = 0

            # OS-level guard proves warm read_roster performs zero disk opens at all.
            sample_worker = writes.node.agent_state_dir / str(_make_agent_uuid(total)) / "agent.db"
            shells_db = writes.node.host_db.parent / "shells.sqlite3"
            writes.node.host_db.chmod(0)
            shells_db.chmod(0)
            sample_worker.chmod(0)
            try:
                warm_snap, warm_recs = await api.read_roster()
            finally:
                writes.node.host_db.chmod(0o600)
                shells_db.chmod(0o600)
                sample_worker.chmod(0o600)
            assert warm_snap == cold_snap
            assert warm_recs == cold_recs
            assert counts["agent_db"] == 0, (
                f"N={total}: warm read_roster opened agent.db {counts['agent_db']} times (expected 0)"
            )
            assert counts["host_db"] == 0, (
                f"N={total}: warm read_roster opened host.db {counts['host_db']} times (expected 0)"
            )
            assert counts["shells_db"] == 0, (
                f"N={total}: warm read_roster opened shells.sqlite3 {counts['shells_db']} times (expected 0)"
            )
            assert cold_host_opens == 1, (
                f"N={total}: cold read_roster opened host.db {cold_host_opens} times (expected O(1) == 1)"
            )
            assert cold_agent_opens == _VISIBLE_COUNT, (
                f"N={total}: cold read_roster opened agent.db {cold_agent_opens} times "
                f"(expected O(visible) == {_VISIBLE_COUNT})"
            )
            assert len(warm_snap.agents) == _VISIBLE_COUNT
            assert all(row.worker_observations is None for row in warm_snap.agents)
            visible_bytes = len(json.dumps(roster_rows(None, (warm_snap,))).encode("utf-8"))
            internal_bytes = len(warm_snap.model_dump_json().encode("utf-8"))
            record_count = len(warm_recs)
            results[total] = (
                cold_host_opens,
                cold_agent_opens,
                counts["agent_db"],
                len(warm_snap.agents),
                visible_bytes,
                internal_bytes,
                record_count,
            )

    assert results[1_000][4] == results[50][4], (
        f"visible roster payload grew with hidden workers: "
        f"N=50 -> {results[50][4]}B, N=1000 -> {results[1_000][4]}B"
    )
    assert results[1_000][5] == results[50][5], (
        f"internal snapshot grew with hidden workers: "
        f"N=50 -> {results[50][5]}B, N=1000 -> {results[1_000][5]}B"
    )
    assert results[1_000][6] == results[50][6] == _VISIBLE_COUNT, (
        f"hydrated records grew with hidden workers: "
        f"N=50 -> {results[50][6]}, N=1000 -> {results[1_000][6]}"
    )


def test_projector_memory_sizes_stay_within_constant_bounds() -> None:
    """Budget 2: saturating a long conversation keeps Projector state strictly bounded."""
    projector = Projector()
    # 6,000 turns * 5 entries = 30,000 entries > SEEN_LIMIT (20,000), saturating every bound.
    for turn in range(6_000):
        _ = projector.feed(
            [
                HumanInput(
                    key=f"h{turn}", order=Order(turn, 0), turn=f"t{turn}", wire_id=None, text="ping"
                ),
                ToolCall(
                    key=f"c{turn}",
                    order=Order(turn, 1),
                    call_id=f"call-{turn}",
                    name="Bash",
                    tool_input={},
                ),
                ToolResult(
                    key=f"r{turn}",
                    order=Order(turn, 2),
                    call_id=f"call-{turn}",
                    content="ok",
                ),
                Anomaly(
                    key=f"a{turn}",
                    order=Order(turn, 3),
                    anomaly=AnomalyKind.UNKNOWN_TYPE,
                    detail=f"kind-{turn}",
                ),
                TurnEnd(key=f"e{turn}", order=Order(turn, 4), turn=f"t{turn}"),
            ]
        )

    sizes = projector.memory_sizes()
    assert sizes["seen"] == SEEN_LIMIT, sizes
    assert sizes["calls"] == CALLS_LIMIT, sizes
    assert sizes["turns"] == TURNS_LIMIT, sizes
    assert sizes["closed"] == TURNS_LIMIT, sizes
    assert sizes["reported"] == REPORTED_LIMIT, sizes
    assert sizes["orphans"] == 0, sizes


@pytest.mark.parametrize("target", ["browser", "computer"])
def test_mcp_wrapper_cold_start_rss_and_import_budget(target: str) -> None:
    """Budget 3: stdio MCP wrappers stay slim in fresh subprocesses."""
    probe = Path(__file__).with_name("wrapper_rss_probe.py")
    out = subprocess.check_output([sys.executable, str(probe), target], text=True, timeout=30)  # noqa: S603
    measured = TypeAdapter(dict[str, object]).validate_json(out)
    forbidden = measured["forbidden"]
    assert forbidden == [], f"{target} wrapper imported heavy modules: {forbidden}"
    rss_raw = measured["rss_mb"]
    assert isinstance(rss_raw, (int, float))
    rss_mb = float(rss_raw)
    assert rss_mb < _WRAPPER_RSS_BUDGET_MB, (
        f"{target} wrapper cold-start RSS {rss_mb:.2f} MB exceeded budget {_WRAPPER_RSS_BUDGET_MB:.1f} MB"
    )
