"""Tests for PR 4 recursive liveness aggregation, bridge working semantics, and SDK status."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveOperations,
    LiveSubagent,
    LiveUserAgent,
)
from base.api_contracts.conversation.timeline_v4 import TimelinePageV4
from base.api_contracts.external_bridge.wire import (
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeStatus,
)
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import (
    read_peer_liveness,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserTimelinePage,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import host_db_connection
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.mcp_subscriptions import (
    read_last_contact,
    record_agent_contact,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import LocalRoutes
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    Interrupt,
    InterruptResult,
    ReadStatus,
    StatusResult,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_calls import (
    LocalAgentCalls,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
    visible_roster,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.fleet.user.user_relay import UserRelay

_ROOT_211 = UUID("0190c000-0000-7000-8000-000000000211")
_CHILD_2101 = UUID("0190c000-0000-7000-8000-000000002101")
_HIDDEN_H1 = UUID("0190c000-0000-7000-8000-0000000000a1")
_IDLE_HIDDEN = UUID("0190c000-0000-7000-8000-0000000000b1")
_ACTIVE_HIDDEN = UUID("0190c000-0000-7000-8000-0000000000b2")
_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(home: Path, agents: tuple[UUID, ...]) -> HostLocalWrites:
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    for agent in agents:
        (home / str(agent)).mkdir()
        writes.activate(agent)
        record_local(writes.node.host_db, writes.node.local_node, agent)
    return writes


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("liveness reads must stay read-only")


def _rows_by_id(body: bytes) -> dict[str, dict[str, object]]:
    payload = TypeAdapter(dict[str, object]).validate_json(body)
    rows = TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])
    return {str(row["agent"]): row for row in rows}


async def test_depth4_transitive_bubbling_across_visible_child(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_228, _CHILD_2697, _HIDDEN_H1))
    roster = {
        _ROOT_228: Harness.ANTIGRAVITY,
        _CHILD_2697: Harness.ANTIGRAVITY,
        _HIDDEN_H1: Harness.ANTIGRAVITY,
    }
    numbers = {_ROOT_228: 228, _CHILD_2697: 2697, _HIDDEN_H1: 9001}
    identities = {
        _CHILD_2697: WorkerIdentity(_ROOT_228, "Child 2697", True, "m"),
        _HIDDEN_H1: WorkerIdentity(_CHILD_2697, "Hidden H1", False, "m"),
    }
    harness_work: dict[UUID, tuple[BackgroundItem, ...]] = {
        _HIDDEN_H1: (
            BackgroundItem(
                BackgroundKind.AGENT,
                "Schedule-only harness worker",
                item_id="hd-1",
                working=False,
                has_live_schedule=True,
                has_live_background=False,
                active_descendants_count=0,
            ),
        )
    }
    activity = UserActivity(
        writes,
        roster,
        numbers.get,
        lambda agent: harness_work.get(agent, ()),
        {},
        identities,
        running_turn_id=lambda _agent: None,
    )
    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: (_ROOT_228, _CHILD_2697, _HIDDEN_H1),
            activity=activity.read,
            local_children=activity.children,
            workers=identities,
        ),
        exchange=None,
    )
    root_liveness = (await relay.agent_liveness(_ROOT_228)).derived
    assert (root_liveness.state, root_liveness.working, root_liveness.active) == (
        "active",
        False,
        True,
    )
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    rows = _rows_by_id(body)
    root = rows[str(_ROOT_228)]
    child = rows[str(_CHILD_2697)]
    assert (
        root["active"],
        root["working"],
        root["liveness"],
        root["active_descendants_count"],
        root["active_hidden_descendants_count"],
        root["active_workers_count"],
    ) == (True, False, "active", 3, 0, 0)
    assert "subagents" not in root
    assert (
        child["active"],
        child["working"],
        child["liveness"],
        child["active_descendants_count"],
        child["active_hidden_descendants_count"],
        child["active_workers_count"],
    ) == (True, False, "active", 2, 2, 2)
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(child["subagents"])
    assert len(subagents) == 1
    assert (
        subagents[0]["agent"],
        subagents[0]["active"],
        subagents[0]["working"],
        subagents[0]["liveness"],
        subagents[0]["status"],
        subagents[0]["active_descendants_count"],
        subagents[0]["active_hidden_descendants_count"],
        subagents[0]["active_workers_count"],
    ) == (str(_HIDDEN_H1), True, False, "active", "idling", 1, 1, 1)


async def test_bridge_working_false_with_active_descendant_timeline_roster_and_sdk(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_228,))
    with writes.local_turn_transaction(_ROOT_228, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    binding = BridgeBinding(
        agent_uuid=_ROOT_228,
        binding_id="d" * 32,
        provider="antigravity",
        native_session_id="cascade-228",
    )
    status_event = BridgeStatus(
        status="running",
        working=False,
        background_items=[
            BridgeBackgroundItem(
                kind="agent",
                description="Idle schedule child",
                item_id="sub-idle-sched",
                started_at=_NOW.timestamp(),
                working=False,
                has_live_schedule=True,
                has_live_background=False,
                active_descendants_count=1,
            ),
            BridgeBackgroundItem(
                kind="schedule",
                description="Nightly poll",
                item_id="sched-1",
                until=_NOW.timestamp() + 1800.0,
            ),
        ],
    )
    with writes.local_turn_transaction(_ROOT_228, write=True) as (conn, _):
        _ = apply_events(
            conn,
            binding,
            [status_event],
        )
    reader = AttachedRunStatusReader(writes, lambda _agent: binding)

    def schedule_work(agent: UUID) -> tuple[BackgroundItem, ...]:
        return tuple(
            item for item in reader.background_work(agent) if item.pending_at(_NOW.timestamp())
        )

    turns = RecordedTurns()
    activity = UserActivity(
        writes,
        {_ROOT_228: Harness.ANTIGRAVITY},
        {_ROOT_228: 228}.get,
        schedule_work,
        {},
        {},
        read_attached_in_conn=reader.read_in_conn,
        has_bridge_binding=lambda _agent: True,
        running_turn_id=turns.running_turn_id,
    )
    routes = LocalRoutes(
        writes,
        turns,
        {_ROOT_228: Harness.ANTIGRAVITY},
        OriginPrincipal("user:fixture"),
        active_bridge_binding=lambda _agent: binding,
        projection=ProjectionReader(writes, now=lambda: _NOW),
    )
    http_status, body, _ = await routes.read_timeline(
        UserTimelinePage(agent=_ROOT_228).model_dump_json().encode()
    )
    assert http_status == 200
    page = TimelinePageV4.model_validate_json(body)
    assert (page.run_status, page.working) == ("idle", False)

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: (_ROOT_228,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    roster_status, roster_body, _ = await relay.live_roster(b"{}")
    assert roster_status == 200
    row = _rows_by_id(roster_body)[str(_ROOT_228)]
    assert (
        row["status"],
        row["working"],
        row["active"],
        row["liveness"],
        row["active_descendants_count"],
        row["active_hidden_descendants_count"],
        row["active_workers_count"],
    ) == ("idling", False, True, "active", 2, 2, 2)
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["subagents"])
    assert (
        subagents[0]["status"],
        subagents[0]["working"],
        subagents[0]["active"],
        subagents[0]["liveness"],
        subagents[0]["has_live_schedule"],
        subagents[0]["active_descendants_count"],
        subagents[0]["active_hidden_descendants_count"],
    ) == ("idling", False, True, "active", True, 1, 1)
    schedules = TypeAdapter(list[dict[str, object]]).validate_python(row["active_schedules"])
    assert schedules[0]["name"] == "Nightly poll"
    assert schedules[0]["next_launch_at"] == "2026-12-21T12:30:00Z"

    local_calls = LocalAgentCalls(
        writes, turns, reader.read_if_attached, None, read_liveness=relay.agent_liveness
    )
    status_result = await local_calls.execute(_ROOT_228, ReadStatus(), OriginPrincipal("user"))
    assert status_result == StatusResult(
        status="idling", working=False, active=True, liveness="active"
    )
    interrupt_result = await local_calls.execute(
        _ROOT_228,
        Interrupt(turn_id=None, operation_key="op-1", message=None),
        OriginPrincipal("user"),
    )
    assert interrupt_result == InterruptResult(interrupted=False, inbox_id=None)
    peer_snapshot = await read_peer_liveness(
        cluster_uuid=_ROOT_228,
        host_node="mini",
        local_node="mini",
        read_running=turns.running_turn_id,
        read_attached=reader.read_if_attached,
        read_liveness=relay.agent_liveness,
        agent_calls=None,
    )
    assert (
        peer_snapshot.status,
        peer_snapshot.working,
        peer_snapshot.active,
        peer_snapshot.liveness,
    ) == ("idling", False, True, "active")

    # Going unavailable must never collapse to idle.
    with writes.local_turn_transaction(_ROOT_228, write=True) as (conn, _):
        _ = apply_events(
            conn,
            binding,
            [BridgeStatus(status="unavailable", working=False)],
        )
    http_status, body, _ = await routes.read_timeline(
        UserTimelinePage(agent=_ROOT_228).model_dump_json().encode()
    )
    assert http_status == 200
    unavailable_page = TimelinePageV4.model_validate_json(body)
    assert (unavailable_page.run_status, unavailable_page.working) == ("unavailable", False)
    with nullcontext():
        _, unavailable_body, _ = await relay.live_roster(b"{}")
        assert _rows_by_id(unavailable_body)[str(_ROOT_228)]["liveness"] == "unavailable"


async def test_a_stopped_main_loop_with_background_work_is_active_not_working(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_228,))
    with writes.local_turn_transaction(_ROOT_228, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    binding = BridgeBinding(
        agent_uuid=_ROOT_228,
        binding_id="d" * 32,
        provider="claude_code",
        native_session_id="session-228",
    )
    reader = AttachedRunStatusReader(writes, lambda _agent: binding)
    activity = UserActivity(
        writes,
        {_ROOT_228: Harness.CLAUDE_CODE},
        {_ROOT_228: 228}.get,
        reader.background_work,
        {},
        {},
        read_attached_in_conn=reader.read_in_conn,
        has_bridge_binding=lambda _agent: True,
        running_turn_id=lambda _agent: None,
    )
    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: (_ROOT_228,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )

    async def row(*items: BridgeBackgroundItem) -> tuple[object, ...]:
        with writes.local_turn_transaction(_ROOT_228, write=True) as (conn, _):
            _ = apply_events(
                conn,
                binding,
                [BridgeStatus(status="idle", working=False, background_items=list(items))],
            )
        status, body, _ = await relay.live_roster(b"{}")
        assert status == 200
        found = _rows_by_id(body)[str(_ROOT_228)]
        return (
            found["working"],
            found["liveness"],
            found.get("active_shells_count", 0),
            found.get("active_descendants_count", 0),
        )

    command = BridgeBackgroundItem(
        kind="command", item_id="bg-1", description="Server", has_live_background=True
    )
    agents = [
        BridgeBackgroundItem(
            kind="agent",
            item_id=ident,
            description=ident,
            working=True,
            has_live_background=True,
        )
        for ident in ("one", "two")
    ]

    assert await row(command, *agents) == (False, "active", 1, 2)
    assert await row() == (False, "idle", 0, 0)


async def test_roster_gives_the_last_contact_of_a_cloud_agent_only(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_228, _CHILD_2697))
    with writes.local_turn_transaction(_ROOT_228, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")
    with writes.local_turn_transaction(_CHILD_2697, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    with host_db_connection(writes.node.host_db) as conn:
        record_agent_contact(conn, str(_ROOT_228), _NOW.isoformat())
    activity = UserActivity(
        writes,
        {_ROOT_228: Harness.CODEX, _CHILD_2697: Harness.CODEX},
        {_ROOT_228: 228, _CHILD_2697: 2697}.get,
        lambda _agent: (),
        {},
        {},
        read_attached_in_conn=AttachedRunStatusReader(writes, lambda _agent: None).read_in_conn,
        running_turn_id=lambda _agent: None,
        last_contact=partial(read_last_contact, writes.node.host_db),
    )
    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: (_ROOT_228, _CHILD_2697),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    rows = _rows_by_id(body)
    assert {row["liveness"] for row in rows.values()} == {"unavailable"}
    assert rows[str(_ROOT_211)]["last_seen_at"] == "2026-12-21T12:00:00Z"
    assert "last_seen_at" not in rows[str(_CHILD_2697)]


async def test_harness_schedule_preserves_description_until_scheduled_at_and_fallback(
    tmp_path: Path,
) -> None:
    until_epoch = datetime(2026, 12, 22, 8, 0, tzinfo=UTC).timestamp()
    fire_epoch = datetime(2026, 12, 21, 15, 30, tzinfo=UTC).timestamp()
    writes = _writes(tmp_path.resolve(), (_ROOT_228,))
    items = (
        BackgroundItem(BackgroundKind.SCHEDULE, "Check CI", item_id="s1", until=until_epoch),
        BackgroundItem(
            BackgroundKind.CRON,
            "Cron tick",
            item_id="s2",
            until=until_epoch,
            scheduled_at=fire_epoch,
        ),
        BackgroundItem(BackgroundKind.WAKEUP, "   ", item_id="s3"),
    )
    activity = UserActivity(
        writes,
        {_ROOT_228: Harness.ANTIGRAVITY},
        lambda _agent: None,
        lambda _agent: items,
        {},
        {},
        running_turn_id=lambda _agent: None,
    )
    row = await activity.read(
        _ROOT_228,
        LiveOperations(submit=True, stop=True),
        lambda _state: None,
        include_schedules=True,
        include_workers=True,
    )
    assert row is not None and row.active_schedules is not None
    by_name = {sched.name: sched for sched in row.active_schedules}
    assert set(by_name) == {"Check CI", "Cron tick", "Harness schedule"}
    from_until = by_name["Check CI"]
    assert from_until.next_launch_at == datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
    assert from_until.run_at == datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
    from_scheduled_at = by_name["Cron tick"]
    assert from_scheduled_at.next_launch_at == datetime(2026, 12, 21, 15, 30, tzinfo=UTC)
    assert from_scheduled_at.run_at is None
    assert by_name["Harness schedule"].next_launch_at is None


def test_inspector_subagents_only_includes_active_descendants() -> None:
    from base.api_contracts.conversation.live_chat import WorkerObservation

    caps = LiveOperations(submit=True, stop=True)
    entries = {
        _ROOT_228: LiveUserAgent(
            agent=_ROOT_228,
            harness=Harness.ANTIGRAVITY,
            node="mini",
            capabilities=caps,
            status="idling",
            working=False,
            subagents=(
                LiveSubagent(
                    source="harness",
                    external_id="idle-h",
                    label="Idle harness",
                    status="idling",
                    harness=Harness.ANTIGRAVITY,
                    node="mini",
                    working=False,
                    active=False,
                    liveness="idle",
                ),
                LiveSubagent(
                    source="harness",
                    external_id="active-h",
                    label="Active harness",
                    status="idling",
                    harness=Harness.ANTIGRAVITY,
                    node="mini",
                    working=False,
                    active=True,
                    liveness="active",
                    has_live_schedule=True,
                ),
            ),
            worker_observations=(
                WorkerObservation(
                    parent=_ROOT_228,
                    worker=LiveSubagent(
                        source="platform",
                        agent=_IDLE_HIDDEN,
                        label="Idle worker",
                        status="idling",
                        harness=Harness.CODEX,
                        node="mini",
                        working=False,
                        active=False,
                        liveness="idle",
                    ),
                ),
                WorkerObservation(
                    parent=_ROOT_228,
                    worker=LiveSubagent(
                        source="platform",
                        agent=_ACTIVE_HIDDEN,
                        label="Active worker",
                        status="idling",
                        harness=Harness.CODEX,
                        node="mini",
                        working=False,
                        active=True,
                        liveness="active",
                        has_live_schedule=True,
                        active_schedules_count=1,
                    ),
                ),
            ),
        )
    }
    (row,) = visible_roster(entries, ())
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["subagents"])
    assert sorted(str(s.get("label")) for s in subagents) == ["Active harness", "Active worker"]
    assert row["active_descendants_count"] == 2
    assert row["active_hidden_descendants_count"] == 2
    assert row["active_workers_count"] == 2
