"""Tests for PR 4 recursive liveness aggregation, bridge working semantics, and SDK status."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.conversation.chat.live_chat import (
    ActiveSchedule,
    LiveAgentParent,
    LiveDescendant,
    LiveOperations,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.conversation.timeline.timeline_v4 import TimelinePageV4
from base.api_contracts.host.transport.external_bridge import (
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeStatus,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.session import BackgroundItem, BackgroundKind
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.capabilities.peer import (
    read_peer_liveness,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    background,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserTimelinePage,
)
from mmhr.agent_host.invocation.host_runtime.host_db import host_db_connection
from mmhr.agent_host.invocation.host_runtime.host_db.mcp_subscriptions import (
    read_last_contact,
    record_agent_contact,
)
from mmhr.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from mmhr.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
)
from mmhr.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from mmhr.agent_host.invocation.host_runtime.routes import LocalRoutes
from mmhr.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    Interrupt,
    InterruptResult,
    ReadStatus,
    StatusResult,
)
from mmhr.agent_host.invocation.host_runtime.user_views.agent_calls import (
    LocalAgentCalls,
)
from mmhr.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus
from mmhr.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from mmhr.agent_host.invocation.host_runtime.user_views.user_roster import (
    visible_roster,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import (
    record_hosted,
    set_runner,
)
from mmhr.deploy_tools.composition.tests.agent_list_fixture import read_list
from mmhr.domain.inbox.host_write import OriginPrincipal
from mmhr.domain.peer_contract.tests.ids import CLUSTER
from mmhr.fleet.user.user_relay import UserRelay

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
        record_hosted(writes.node.host_db, agent)
    return writes


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("liveness reads must stay read-only")


def _rows_by_id(body: bytes) -> dict[str, dict[str, object]]:
    payload = TypeAdapter(dict[str, object]).validate_json(body)
    rows = TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])
    return {str(row["agent"]): row for row in rows}


async def test_depth4_transitive_bubbling_across_visible_child(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_211, _CHILD_2101, _HIDDEN_H1))
    roster = {
        _ROOT_211: Harness.ANTIGRAVITY,
        _CHILD_2101: Harness.ANTIGRAVITY,
        _HIDDEN_H1: Harness.ANTIGRAVITY,
    }
    numbers = {_ROOT_211: 211, _CHILD_2101: 2101, _HIDDEN_H1: 9001}
    identities = {
        _CHILD_2101: WorkerIdentity(_ROOT_211, "Child 2101", True, "m"),
        _HIDDEN_H1: WorkerIdentity(_CHILD_2101, "Hidden H1", False, "m"),
    }
    harness_work: dict[UUID, tuple[BackgroundItem, ...]] = {
        _HIDDEN_H1: (
            BackgroundItem(
                BackgroundKind.AGENT,
                "Schedule-only harness worker",
                item_id="hd-1",
            ),
            BackgroundItem(BackgroundKind.SCHEDULE, "Poll", item_id="hd-1:poll", parent_id="hd-1"),
        )
    }
    activity = UserActivity(
        writes,
        roster,
        numbers.get,
        background(lambda agent: harness_work.get(agent, ())),
        {},
        identities,
        running_turn_id=lambda _agent: None,
    )
    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: (_ROOT_211, _CHILD_2101, _HIDDEN_H1),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
            workers=identities,
        ),
        exchange=None,
    )
    root_liveness = (await relay.agent_liveness(_ROOT_211)).derived
    assert (root_liveness.state, root_liveness.working, root_liveness.active) == (
        "active",
        False,
        True,
    )
    status, body, _ = await read_list(relay)
    assert status == 200
    rows = _rows_by_id(body)
    root = rows[str(_ROOT_211)]
    child = rows[str(_CHILD_2101)]
    assert (
        root["active"],
        root["working"],
        root["liveness"],
        root["active_descendants_count"],
    ) == (True, False, "active", 3)
    assert "descendants" not in root
    assert (
        child["active"],
        child["working"],
        child["liveness"],
        child["active_descendants_count"],
    ) == (True, False, "active", 2)
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(child["descendants"])
    assert [(one["external_id"], one["parent_id"]) for one in subagents] == [
        (None, None),
        ("hd-1", str(_HIDDEN_H1)),
    ]
    assert (
        subagents[0]["agent"],
        subagents[0]["active"],
        subagents[0]["working"],
        subagents[0]["liveness"],
        subagents[0]["status"],
        subagents[0]["active_descendants_count"],
    ) == (str(_HIDDEN_H1), True, False, "active", "idling", 1)


def _assert_schedule_times(root_schedules: object, child_schedules: object) -> None:
    schedules = TypeAdapter(list[dict[str, object]]).validate_python(root_schedules)
    assert schedules[0]["name"] == "Nightly poll"
    assert schedules[0]["next_launch_at"] is None
    assert schedules[0]["run_at"] is None
    assert schedules[0]["trigger_kind"] is None
    assert schedules[0]["expires_at"] == "2026-12-21T12:30:00Z"
    nested = TypeAdapter(list[dict[str, object]]).validate_python(child_schedules)
    assert nested[0]["next_launch_at"] == "2026-12-21T12:03:00Z"
    assert nested[0]["expires_at"] == "2026-12-22T12:00:00Z"
    assert nested[0]["cron_expr"] == "*/5 * * * *"
    assert nested[0]["timezone"] == "UTC"


async def test_bridge_working_false_with_active_descendant_timeline_roster_and_sdk(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_211,))
    set_runner(writes.node.host_db, _ROOT_211, Runner.BRIDGE)
    binding = BridgeBinding(
        agent_uuid=_ROOT_211,
        binding_id="d" * 32,
        provider="antigravity",
        native_session_id="cascade-211",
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
            ),
            BridgeBackgroundItem(
                kind="agent",
                description="Its own sub-agent",
                item_id="sub-nested",
                parent_id="sub-idle-sched",
                working=True,
            ),
            BridgeBackgroundItem(
                kind="cron",
                description="Its own cron",
                item_id="sub-cron",
                parent_id="sub-idle-sched",
                cron_expr="*/5 * * * *",
                timezone="UTC",
                scheduled_at=_NOW.timestamp() + 180,
                until=_NOW.timestamp() + 86400,
            ),
            BridgeBackgroundItem(
                kind="schedule",
                description="Nightly poll",
                item_id="sched-1",
                until=_NOW.timestamp() + 1800.0,
            ),
        ],
    )
    with writes.local_turn_transaction(_ROOT_211, write=True) as (conn, _):
        apply_events(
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
        {_ROOT_211: Harness.ANTIGRAVITY},
        {_ROOT_211: 211}.get,
        background(schedule_work),
        {},
        {},
        read_attached_in_conn=reader.read_in_conn,
        has_bridge_binding=lambda _agent: True,
        running_turn_id=turns.running_turn_id,
    )
    routes = LocalRoutes(
        writes,
        turns,
        {_ROOT_211: Harness.ANTIGRAVITY},
        OriginPrincipal("user:fixture"),
        read_attached_in_conn=reader.read_in_conn,
        projection=ProjectionReader(writes, now=lambda: _NOW),
    )
    http_status, body, _ = await routes.read_timeline(
        UserTimelinePage(agent=_ROOT_211).model_dump_json().encode()
    )
    assert http_status == 200
    page = TimelinePageV4.model_validate_json(body)
    assert page.run_status == "idle"

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: (_ROOT_211,),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
        ),
        exchange=None,
    )
    roster_status, roster_body, _ = await read_list(relay)
    assert roster_status == 200
    row = _rows_by_id(roster_body)[str(_ROOT_211)]
    assert (
        row["status"],
        row["working"],
        row["active"],
        row["liveness"],
        row["active_descendants_count"],
        row["active_schedules_count"],
    ) == ("idling", False, True, "active", 2, 1)
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["descendants"])
    assert (
        subagents[0]["status"],
        subagents[0]["working"],
        subagents[0]["active"],
        subagents[0]["liveness"],
        subagents[0]["active_schedules_count"],
        subagents[0]["active_descendants_count"],
    ) == ("idling", False, True, "active", 1, 1)
    _assert_schedule_times(row["active_schedules"], subagents[0]["active_schedules"])

    local_calls = LocalAgentCalls(
        writes, turns, reader.read_if_attached, None, read_liveness=relay.agent_liveness
    )
    status_result = await local_calls.execute(_ROOT_211, ReadStatus(), OriginPrincipal("user"))
    assert status_result == StatusResult(
        status="idling", working=False, active=True, liveness="active"
    )
    interrupt_result = await local_calls.execute(
        _ROOT_211,
        Interrupt(turn_id=None, operation_key="op-1", message=None),
        OriginPrincipal("user"),
    )
    assert interrupt_result == InterruptResult(interrupted=False, inbox_id=None)
    peer_snapshot = await read_peer_liveness(
        cluster_uuid=_ROOT_211,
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
    with writes.local_turn_transaction(_ROOT_211, write=True) as (conn, _):
        apply_events(
            conn,
            binding,
            [BridgeStatus(status="unavailable", working=False)],
        )
    http_status, body, _ = await routes.read_timeline(
        UserTimelinePage(agent=_ROOT_211).model_dump_json().encode()
    )
    assert http_status == 200
    unavailable_page = TimelinePageV4.model_validate_json(body)
    assert unavailable_page.run_status == "unavailable"
    with nullcontext():
        _, unavailable_body, _ = await read_list(relay)
        assert _rows_by_id(unavailable_body)[str(_ROOT_211)]["liveness"] == "unavailable"


async def test_a_stopped_main_loop_with_background_work_is_active_not_working(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_211,))
    set_runner(writes.node.host_db, _ROOT_211, Runner.BRIDGE)
    binding = BridgeBinding(
        agent_uuid=_ROOT_211,
        binding_id="d" * 32,
        provider="claude_code",
        native_session_id="session-211",
    )
    reader = AttachedRunStatusReader(writes, lambda _agent: binding)
    activity = UserActivity(
        writes,
        {_ROOT_211: Harness.CLAUDE_CODE},
        {_ROOT_211: 211}.get,
        background(reader.background_work),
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
            local_agents=lambda: (_ROOT_211,),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
        ),
        exchange=None,
    )

    async def row(*items: BridgeBackgroundItem) -> tuple[object, ...]:
        with writes.local_turn_transaction(_ROOT_211, write=True) as (conn, _):
            apply_events(
                conn,
                binding,
                [BridgeStatus(status="idle", working=False, background_items=list(items))],
            )
        status, body, _ = await read_list(relay)
        assert status == 200
        found = _rows_by_id(body)[str(_ROOT_211)]
        return (
            found["working"],
            found["liveness"],
            found.get("active_shells_count", 0),
            found.get("active_descendants_count", 0),
        )

    command = BridgeBackgroundItem(kind="command", item_id="bg-1", description="Server")
    agents = [
        BridgeBackgroundItem(
            kind="agent",
            item_id=ident,
            description=ident,
            working=True,
        )
        for ident in ("one", "two")
    ]

    assert await row(command, *agents) == (False, "active", 1, 2)
    assert await row() == (False, "idle", 0, 0)


async def test_roster_gives_the_last_contact_of_a_cloud_agent_only(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve(), (_ROOT_211, _CHILD_2101))
    set_runner(writes.node.host_db, _ROOT_211, Runner.CLOUD)
    set_runner(writes.node.host_db, _CHILD_2101, Runner.BRIDGE)
    with host_db_connection(writes.node.host_db) as conn:
        record_agent_contact(conn, str(_ROOT_211), _NOW.isoformat())
    activity = UserActivity(
        writes,
        {_ROOT_211: Harness.CODEX, _CHILD_2101: Harness.CODEX},
        {_ROOT_211: 211, _CHILD_2101: 2101}.get,
        background(),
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
            local_agents=lambda: (_ROOT_211, _CHILD_2101),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
        ),
        exchange=None,
    )
    status, body, _ = await read_list(relay)
    assert status == 200
    rows = _rows_by_id(body)
    assert {row["liveness"] for row in rows.values()} == {"unavailable"}
    assert rows[str(_ROOT_211)]["last_seen_at"] == "2026-12-21T12:00:00Z"
    assert "last_seen_at" not in rows[str(_CHILD_2101)]


def test_inspector_subagents_only_includes_active_descendants() -> None:
    from base.api_contracts.conversation.chat.live_chat import WorkerObservation

    caps = LiveOperations(stop=True)
    entries = {
        _ROOT_211: LiveUserAgent(
            agent=_ROOT_211,
            harness=Harness.ANTIGRAVITY,
            node="mini",
            capabilities=caps,
            status="idling",
            working=False,
            descendants=(
                LiveDescendant(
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
                LiveDescendant(
                    source="harness",
                    external_id="active-h",
                    label="Active harness",
                    status="idling",
                    harness=Harness.ANTIGRAVITY,
                    node="mini",
                    working=False,
                    active=True,
                    liveness="active",
                    has_live_background=True,
                ),
            ),
            worker_observations=(
                WorkerObservation(
                    parent=_ROOT_211,
                    worker=LiveDescendant(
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
                    parent=_ROOT_211,
                    worker=LiveDescendant(
                        source="platform",
                        agent=_ACTIVE_HIDDEN,
                        label="Active worker",
                        status="idling",
                        harness=Harness.CODEX,
                        node="mini",
                        working=False,
                        active=True,
                        liveness="active",
                        active_schedules_count=1,
                    ),
                ),
            ),
        )
    }
    (row,) = visible_roster(entries, ())
    subagents = TypeAdapter(list[dict[str, object]]).validate_python(row["descendants"])
    assert sorted(str(s.get("label")) for s in subagents) == ["Active harness", "Active worker"]
    assert row["active_descendants_count"] == 2


def test_visible_roster_lists_all_active_descendants_without_cap() -> None:
    from base.api_contracts.conversation.chat.live_chat import WorkerObservation

    count = 70
    observations = tuple(
        WorkerObservation(
            parent=_ROOT_211,
            worker=LiveDescendant(
                source="harness",
                external_id=f"sub-{i}",
                label=f"Subagent {i}",
                status="running",
                harness=Harness.CODEX,
                node="mini",
                working=True,
                active=True,
                liveness="working",
            ),
        )
        for i in range(count)
    )
    entries = {
        _ROOT_211: LiveUserAgent(
            agent=_ROOT_211,
            alias="211",
            status="idling",
            harness=Harness.CODEX,
            node="mini",
            working=False,
            active=True,
            liveness="active",
            capabilities=LiveOperations(stop=True),
            worker_observations=observations,
        )
    }
    (row,) = visible_roster(entries, ())
    listed = TypeAdapter(list[dict[str, object]]).validate_python(row["descendants"])
    assert row["active_descendants_count"] == count
    assert len(listed) == count


def test_opening_a_hidden_agent_preserves_both_agents_descendants() -> None:
    nested_hidden = UUID("019e0000-0000-7000-8000-000000000214")
    hidden_worker = LiveDescendant(
        source="platform",
        agent=_ACTIVE_HIDDEN,
        alias="212",
        label="Hidden entry worker",
        status="running",
        harness=Harness.CODEX,
        node="mini",
        display_to_user=False,
        working=True,
        active=True,
        liveness="working",
    )
    entries = {
        _ROOT_211: LiveUserAgent(
            agent=_ROOT_211,
            alias="211",
            status="idling",
            harness=Harness.CODEX,
            node="mini",
            working=False,
            active=True,
            liveness="active",
            capabilities=LiveOperations(stop=True),
        ),
        _ACTIVE_HIDDEN: LiveUserAgent(
            agent=_ACTIVE_HIDDEN,
            alias="212",
            parent=LiveAgentParent(agent=_ROOT_211, alias="211"),
            worker=hidden_worker,
            status="running",
            harness=Harness.CODEX,
            node="mini",
            working=True,
            active=True,
            liveness="working",
            capabilities=LiveOperations(stop=True),
            worker_observations=(
                WorkerObservation(
                    parent=_ACTIVE_HIDDEN,
                    worker=LiveDescendant(
                        source="platform",
                        agent=nested_hidden,
                        label="Nested hidden worker",
                        status="running",
                        harness=Harness.CODEX,
                        node="mini",
                        display_to_user=False,
                        working=True,
                        active=True,
                        liveness="working",
                    ),
                ),
                WorkerObservation(
                    parent=_ACTIVE_HIDDEN,
                    worker=LiveDescendant(
                        source="harness",
                        external_id="sub-under-hidden",
                        label="Harness under hidden",
                        status="running",
                        harness=Harness.CODEX,
                        node="mini",
                        working=True,
                        active=True,
                        liveness="working",
                    ),
                ),
            ),
        ),
    }

    # Unfocused: hidden entry is NOT a top-level roster row, and appears (with its nested
    # hidden and harness children) under its parent's descendants, matching the count exactly.
    (root_row,) = visible_roster(entries, ())
    assert root_row["agent"] == str(_ROOT_211)
    assert root_row["active_descendants_count"] == 3
    listed = TypeAdapter(list[dict[str, object]]).validate_python(root_row["descendants"])
    assert {
        str(one.get("agent") or one.get("external_id")): one.get("parent_id") for one in listed
    } == {
        str(_ACTIVE_HIDDEN): None,
        str(nested_hidden): str(_ACTIVE_HIDDEN),
        "sub-under-hidden": str(_ACTIVE_HIDDEN),
    }

    # The focus gets an inspector row, which still has no sidebar row.
    rows = {
        str(row["agent"]): row
        for row in visible_roster(entries, (), focus=RosterFocus(agent=_ACTIVE_HIDDEN))
    }
    assert set(rows) == {str(_ROOT_211), str(_ACTIVE_HIDDEN)}
    assert rows[str(_ROOT_211)]["active_descendants_count"] == 3
    assert rows[str(_ROOT_211)]["descendants"] == listed
    child_listed = TypeAdapter(list[dict[str, object]]).validate_python(
        rows[str(_ACTIVE_HIDDEN)]["descendants"]
    )
    assert rows[str(_ACTIVE_HIDDEN)]["active_descendants_count"] == 2
    assert {str(one.get("agent") or one.get("external_id")) for one in child_listed} == {
        str(nested_hidden),
        "sub-under-hidden",
    }


def test_descendant_activity_stops_at_a_visible_grandchild() -> None:
    root = LiveUserAgent(
        agent=_ROOT_211, harness=Harness.CODEX, node="mini", capabilities=LiveOperations(stop=True)
    )
    grandchild = LiveUserAgent(
        agent=_CHILD_2101,
        harness=Harness.CODEX,
        node="mini",
        capabilities=LiveOperations(stop=True),
        parent=LiveAgentParent(agent=_IDLE_HIDDEN),
        active_schedules=(
            ActiveSchedule(
                id=1,
                external_id=None,
                source="platform",
                name="Heartbeat",
                status="scheduled",
                trigger_kind="every",
                interval_seconds=600,
                cron_expr=None,
                run_at=None,
                timezone="UTC",
                next_launch_at=_NOW,
            ),
        ),
    )
    relay = LiveDescendant(agent=_IDLE_HIDDEN, status="idling", harness=Harness.CODEX, node="mini")
    entries = {_ROOT_211: root, _CHILD_2101: grandchild}
    workers = (WorkerObservation(parent=_ROOT_211, worker=relay),)

    rows = {row["agent"]: row for row in visible_roster(entries, workers)}
    assert rows[str(_ROOT_211)]["active"] is True
    assert rows[str(_ROOT_211)]["active_descendants_count"] == 2
    assert "descendants" not in rows[str(_ROOT_211)]
    assert rows[str(_CHILD_2101)]["parent"] == {"agent": str(_ROOT_211), "alias": None}
    assert rows[str(_CHILD_2101)]["active_schedules_count"] == 1

    helper = LiveDescendant(
        source="harness",
        external_id="hidden-helper",
        status="running",
        harness=Harness.CODEX,
        node="mini",
    )
    rows = {
        row["agent"]: row
        for row in visible_roster(
            entries, (*workers, WorkerObservation(parent=_IDLE_HIDDEN, worker=helper))
        )
    }
    assert rows[str(_ROOT_211)]["active_descendants_count"] == 3
    listed = TypeAdapter(list[dict[str, object]]).validate_python(
        rows[str(_ROOT_211)]["descendants"]
    )
    assert [one.get("agent") or one.get("external_id") for one in listed] == [
        str(_IDLE_HIDDEN),
        "hidden-helper",
    ]
    assert listed[0]["active_descendants_count"] == 2
    assert listed[1]["parent_id"] == str(_IDLE_HIDDEN)


def test_visible_row_preserves_unlisted_background_after_foreground_ends() -> None:
    waiting = LiveUserAgent(
        agent=_ROOT_211,
        harness=Harness.ANTIGRAVITY,
        node="fixture",
        capabilities=LiveOperations(stop=False),
        working=False,
        has_live_background=True,
    )
    (row,) = visible_roster({_ROOT_211: waiting}, ())
    assert "has_live_background" not in row
    assert (row["working"], row["active"], row["liveness"]) == (False, True, "active")
    assert "shells" not in row and "active_shells_count" not in row
