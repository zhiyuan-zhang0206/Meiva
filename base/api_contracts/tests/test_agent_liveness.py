from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_liveness import (
    AgentLivenessState,
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
    derive_state,
)
from base.api_contracts.conversation.live_chat import (
    LiveOperations,
    LiveRosterAgent,
)
from base.api_contracts.external_bridge.wire import BridgeBackgroundItem, BridgeStatus
from base.api_contracts.harness.values import AttachedRunStatus, agent_liveness_from_attached

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")


@pytest.mark.parametrize(
    ("reachable", "working", "active", "expected"),
    [
        (False, True, True, "unavailable"),
        (True, True, False, "working"),
        (True, False, True, "active"),
        (True, False, False, "idle"),
    ],
)
def test_derive_state_truth_table(
    reachable: bool, working: bool, active: bool, expected: AgentLivenessState
) -> None:
    assert derive_state(reachable=reachable, working=working, active=active) == expected


def test_empty_graph_and_input_validation() -> None:
    assert derive_liveness_graph(()) == {}
    assert derive_liveness_graph({}) == {}
    with pytest.raises(ValueError, match="duplicate agent_id"):
        _ = derive_liveness_graph((NodeActivityFacts("a"), NodeActivityFacts("a")))
    with pytest.raises(ValueError, match="does not match"):
        _ = derive_liveness_graph({"wrong": NodeActivityFacts("right")})


def _liveness(derived: DerivedLiveness) -> DerivedLiveness:
    """`derived` without the subtree summaries."""
    return replace(derived, working_descendants_count=0, shells_count=0, schedules_count=0)


def test_every_summary_climbs_three_levels_and_working_does_not() -> None:
    # An Agent above a hidden Agent above a harness's sub-agent above its leaves.
    nodes = (
        NodeActivityFacts("root", visible_to_user=True, children=("agent",)),
        NodeActivityFacts("agent", children=("sub",)),
        NodeActivityFacts("sub", children=("busy", "shell", "timer")),
        NodeActivityFacts("busy", working=True),
        NodeActivityFacts("shell", shells=2),
        NodeActivityFacts("timer", schedules=1),
    )
    root = derive_liveness_graph(nodes)["root"]
    assert (root.working, root.active, root.state) == (False, True, "active")
    assert (root.active_descendants_count, root.working_descendants_count) == (5, 1)
    assert (root.shells_count, root.schedules_count) == (2, 1)


def test_depth_four_nesting_and_visible_boundary_projection() -> None:
    nodes = (
        NodeActivityFacts("root", visible_to_user=True, children=("visible_child",)),
        NodeActivityFacts("visible_child", visible_to_user=True, children=("hidden_worker",)),
        NodeActivityFacts("hidden_worker", visible_to_user=False, children=("harness_child",)),
        NodeActivityFacts("harness_child", visible_to_user=False, children=("grandchild",)),
        NodeActivityFacts("grandchild", visible_to_user=False, schedules=1),
    )
    derived = derive_liveness_graph(nodes)
    assert _liveness(derived["grandchild"]) == DerivedLiveness(
        True, False, True, "active", 0, 0, 0, 0, 0
    )
    assert _liveness(derived["harness_child"]) == DerivedLiveness(
        True, False, True, "active", 1, 1, 0, 0, 0
    )
    assert _liveness(derived["hidden_worker"]) == DerivedLiveness(
        True, False, True, "active", 2, 2, 0, 0, 0
    )
    assert _liveness(derived["visible_child"]) == DerivedLiveness(
        True, False, True, "active", 3, 3, 0, 0, 0
    )
    assert _liveness(derived["root"]) == DerivedLiveness(True, False, True, "active", 4, 0, 0, 0, 0)


def test_mixed_visible_and_hidden_subtrees_and_idle_visible_child() -> None:
    nodes = {
        "root": NodeActivityFacts(
            "root",
            visible_to_user=True,
            children=("vis_active", "vis_idle", "hidden_a"),
        ),
        "vis_active": NodeActivityFacts(
            "vis_active", visible_to_user=True, children=("h_under_v",)
        ),
        "h_under_v": NodeActivityFacts("h_under_v", working=True),
        "vis_idle": NodeActivityFacts("vis_idle", visible_to_user=True),
        "hidden_a": NodeActivityFacts("hidden_a", children=("hidden_b", "idle_leaf")),
        "hidden_b": NodeActivityFacts("hidden_b", background=True),
        "idle_leaf": NodeActivityFacts("idle_leaf"),
    }
    derived = derive_liveness_graph(nodes)
    assert _liveness(derived["root"]) == DerivedLiveness(True, False, True, "active", 4, 2, 0, 0, 0)
    assert _liveness(derived["vis_active"]) == DerivedLiveness(
        True, False, True, "active", 1, 1, 0, 0, 0
    )
    assert _liveness(derived["vis_idle"]) == DerivedLiveness(
        True, False, False, "idle", 0, 0, 0, 0, 0
    )
    assert _liveness(derived["hidden_a"]) == DerivedLiveness(
        True, False, True, "active", 1, 1, 0, 0, 0
    )
    assert _liveness(derived["idle_leaf"]) == DerivedLiveness(
        True, False, False, "idle", 0, 0, 0, 0, 0
    )


def test_dag_deduplication_dual_path_and_dangling_edges() -> None:
    nodes = (
        NodeActivityFacts(
            "root",
            visible_to_user=True,
            children=("vis", "hidden_bridge", "missing", "hidden_bridge", "also_missing"),
        ),
        NodeActivityFacts("vis", visible_to_user=True, children=("shared",)),
        NodeActivityFacts("hidden_bridge", children=("shared",)),
        NodeActivityFacts("shared", working=True),
    )
    derived = derive_liveness_graph(nodes)
    assert _liveness(derived["root"]) == DerivedLiveness(True, False, True, "active", 3, 2, 0, 0, 0)
    assert _liveness(derived["vis"]) == DerivedLiveness(True, False, True, "active", 1, 1, 0, 0, 0)
    assert _liveness(derived["hidden_bridge"]) == DerivedLiveness(
        True, False, True, "active", 1, 1, 0, 0, 0
    )


def test_cycles_and_self_loops_terminate_without_self_counting() -> None:
    active_cycle = (
        NodeActivityFacts("a", children=("a", "b")),
        NodeActivityFacts("b", children=("c",)),
        NodeActivityFacts("c", background=True, children=("a",)),
    )
    derived = derive_liveness_graph(active_cycle)
    assert _liveness(derived["a"]) == DerivedLiveness(True, False, True, "active", 2, 2, 0, 0, 0)
    assert _liveness(derived["b"]) == DerivedLiveness(True, False, True, "active", 2, 2, 0, 0, 0)
    assert _liveness(derived["c"]) == DerivedLiveness(True, False, True, "active", 2, 2, 0, 0, 0)

    idle_cycle = (
        NodeActivityFacts("x", children=("y",)),
        NodeActivityFacts("y", children=("x",)),
    )
    assert derive_liveness_graph(idle_cycle) == {
        "x": DerivedLiveness(True, False, False, "idle", 0, 0, 0, 0, 0),
        "y": DerivedLiveness(True, False, False, "idle", 0, 0, 0, 0, 0),
    }


def test_unreachable_parent_bubbles_descendant_activity_while_staying_unavailable() -> None:
    derived = derive_liveness_graph(
        (
            NodeActivityFacts("parent", reachable=False, children=("child",)),
            NodeActivityFacts("child", reachable=True, working=True),
        )
    )
    assert _liveness(derived["parent"]) == DerivedLiveness(
        False, False, True, "unavailable", 1, 1, 0, 0, 0
    )
    assert _liveness(derived["child"]) == DerivedLiveness(
        True, True, True, "working", 0, 0, 0, 0, 0
    )


@pytest.mark.parametrize(
    ("status", "working", "has_live_background", "expected"),
    [
        ("unavailable", True, True, "unavailable"),
        ("running", None, False, "working"),
        ("running", False, False, "active"),
        ("idle", None, False, "idle"),
        ("idle", False, True, "active"),
    ],
)
def test_agent_liveness_from_attached(
    status: AttachedRunStatus,
    working: bool | None,
    has_live_background: bool,
    expected: AgentLivenessState,
) -> None:
    assert (
        agent_liveness_from_attached(
            status,
            working=working,
            has_live_background=has_live_background,
        )
        == expected
    )


def test_bridge_and_timeline_wire_round_trip() -> None:
    legacy_status = BridgeStatus(status="idle")
    assert legacy_status.working is None
    assert "working" not in legacy_status.model_dump(mode="json")
    assert BridgeStatus.model_validate_json(legacy_status.model_dump_json()) == legacy_status

    status = BridgeStatus(
        status="running",
        working=False,
        background_items=[
            BridgeBackgroundItem(
                kind="agent",
                description="worker",
                working=False,
                parent_id="worker-above",
            )
        ],
    )
    assert BridgeStatus.model_validate_json(status.model_dump_json()) == status
    with pytest.raises(ValidationError):
        _ = BridgeStatus.model_validate({"kind": "status", "status": "idle", "working": 1})
    with pytest.raises(ValidationError):
        _ = BridgeBackgroundItem(kind="agent", description="bad", parent_id="")


def test_live_chat_liveness_wire_round_trip_and_invariants() -> None:
    caps = LiveOperations(stop=True)
    legacy_roster = LiveRosterAgent(
        agent=_AGENT, harness="codex", node="mini", capabilities=caps, alias="1"
    )
    legacy_dump = legacy_roster.model_dump(mode="json")
    for key in (
        "working",
        "active",
        "liveness",
        "active_descendants_count",
        "active_hidden_descendants_count",
    ):
        assert key not in legacy_dump

    roster = LiveRosterAgent(
        agent=_AGENT,
        harness="codex",
        node="mini",
        capabilities=caps,
        alias="1",
        working=False,
        active=True,
        liveness="active",
        active_descendants_count=4,
        active_hidden_descendants_count=2,
    )
    assert LiveRosterAgent.model_validate_json(roster.model_dump_json()) == roster

    for bad in (
        {"working": True, "active": False},
        {"active": False, "active_descendants_count": 1},
        {"active_descendants_count": 1, "active_hidden_descendants_count": 2},
        {"working": False, "active": True, "liveness": "working"},
    ):
        with pytest.raises(ValidationError):
            _ = LiveRosterAgent.model_validate(
                {
                    "agent": str(_AGENT),
                    "harness": "codex",
                    "node": "mini",
                    "capabilities": {"stop": True},
                    "alias": "1",
                    **bad,
                }
            )
