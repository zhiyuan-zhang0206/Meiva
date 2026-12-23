from __future__ import annotations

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


def test_depth_four_nesting_and_visible_boundary_projection() -> None:
    nodes = (
        NodeActivityFacts("root", visible_to_user=True, children=("visible_child",)),
        NodeActivityFacts("visible_child", visible_to_user=True, children=("hidden_worker",)),
        NodeActivityFacts(
            "hidden_worker", visible_to_user=False, harness_descendants=("harness_child",)
        ),
        NodeActivityFacts("harness_child", visible_to_user=False, children=("grandchild",)),
        NodeActivityFacts("grandchild", visible_to_user=False, has_live_schedule=True),
    )
    derived = derive_liveness_graph(nodes)
    assert derived["grandchild"] == DerivedLiveness(True, False, True, "active", 0, 0)
    assert derived["harness_child"] == DerivedLiveness(True, False, True, "active", 1, 1)
    assert derived["hidden_worker"] == DerivedLiveness(True, False, True, "active", 2, 2)
    assert derived["visible_child"] == DerivedLiveness(True, False, True, "active", 3, 3)
    assert derived["root"] == DerivedLiveness(True, False, True, "active", 4, 0)


def test_dag_deduplication_dual_path_and_dangling_edges() -> None:
    nodes = (
        NodeActivityFacts(
            "root",
            visible_to_user=True,
            children=("vis", "hidden_bridge", "missing"),
            harness_descendants=("hidden_bridge", "also_missing"),
        ),
        NodeActivityFacts("vis", visible_to_user=True, children=("shared",)),
        NodeActivityFacts("hidden_bridge", children=("shared",)),
        NodeActivityFacts("shared", working=True),
    )
    derived = derive_liveness_graph(nodes)
    assert derived["root"] == DerivedLiveness(True, False, True, "active", 3, 2)
    assert derived["vis"] == DerivedLiveness(True, False, True, "active", 1, 1)
    assert derived["hidden_bridge"] == DerivedLiveness(True, False, True, "active", 1, 1)


def test_cycles_and_self_loops_terminate_without_self_counting() -> None:
    active_cycle = (
        NodeActivityFacts("a", children=("a", "b")),
        NodeActivityFacts("b", children=("c",)),
        NodeActivityFacts("c", has_live_background=True, children=("a",)),
    )
    derived = derive_liveness_graph(active_cycle)
    assert derived["a"] == DerivedLiveness(True, False, True, "active", 2, 2)
    assert derived["b"] == DerivedLiveness(True, False, True, "active", 2, 2)
    assert derived["c"] == DerivedLiveness(True, False, True, "active", 2, 2)

    idle_cycle = (
        NodeActivityFacts("x", children=("y",)),
        NodeActivityFacts("y", children=("x",)),
    )
    assert derive_liveness_graph(idle_cycle) == {
        "x": DerivedLiveness(True, False, False, "idle", 0, 0),
        "y": DerivedLiveness(True, False, False, "idle", 0, 0),
    }


def test_unreachable_parent_bubbles_descendant_activity_while_staying_unavailable() -> None:
    derived = derive_liveness_graph(
        (
            NodeActivityFacts("parent", reachable=False, children=("child",)),
            NodeActivityFacts("child", reachable=True, working=True),
        )
    )
    assert derived["parent"] == DerivedLiveness(False, False, True, "unavailable", 1, 1)
    assert derived["child"] == DerivedLiveness(True, True, True, "working", 0, 0)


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
                has_live_schedule=True,
                has_live_background=True,
                active_descendants_count=3,
            )
        ],
    )
    assert BridgeStatus.model_validate_json(status.model_dump_json()) == status
    with pytest.raises(ValidationError):
        _ = BridgeStatus.model_validate({"kind": "status", "status": "idle", "working": 1})
    with pytest.raises(ValidationError):
        _ = BridgeBackgroundItem(kind="agent", description="bad", active_descendants_count=-1)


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
