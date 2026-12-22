"""Tests for preserving authoritative timing across Bridge projection updates."""

from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus
from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeProjection
from base.api_contracts.harness.values import TimelineItem
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="fixture-cascade",
)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _work_proj(
    item_id: str,
    position: int,
    *,
    kind: Literal["tool_call", "tool_call_output", "reasoning"] = "tool_call",
    started_at: str | None = None,
    ended_at: str | None = None,
    activity_pending: bool | None = None,
) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id="main:agy:1",
        provider_item_id=item_id,
        item=TimelineItem(
            item_id=item_id,
            kind=kind,
            payload=f"step-{position}",
            started_at=started_at,
            ended_at=ended_at,
            activity_pending=activity_pending,
        ),
    )


def test_bridge_projection_preserves_started_at_and_clamps_negative_spans(
    tmp_path: Path,
) -> None:
    node = HostLocalNode(
        tmp_path, tmp_path / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (tmp_path / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _NoWake())
    writes.activate(AGENT)
    record_local(node.host_db, node.local_node, AGENT)

    events = [
        _work_proj(
            "h2.0.0",
            1,
            started_at="2026-12-21T18:00:06Z",
            ended_at=None,
            activity_pending=True,
        ),
        _work_proj(
            "h2.0.0",
            1,
            started_at=None,
            ended_at="2026-12-21T18:00:35Z",
            activity_pending=False,
        ),
        _work_proj(
            "h2.0.0",
            1,
            started_at="2026-12-21T18:00:10Z",
            ended_at=None,
            activity_pending=False,
        ),
        _work_proj(
            "h3.0.0",
            2,
            kind="tool_call_output",
            started_at="2026-12-21T18:00:40Z",
            ended_at="2026-12-21T18:00:30Z",
        ),
        _work_proj(
            "h4.0.0",
            3,
            kind="reasoning",
            started_at=None,
            ended_at=None,
        ),
        _work_proj(
            "h4.0.0",
            3,
            kind="reasoning",
            started_at="2026-12-21T18:01:00Z",
            ended_at="2026-12-21T18:01:12Z",
        ),
    ]
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = apply_events(conn, _SCOPE, events)

    br_prefix = "br:" + "a" * 32
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        store = TimelineStoreV4()
        streamed = store.get_item(conn, f"{br_prefix}:h2.0.0")
        skewed = store.get_item(conn, f"{br_prefix}:h3.0.0")
        upgraded = store.get_item(conn, f"{br_prefix}:h4.0.0")
    assert streamed is not None
    assert streamed.status is TimelineItemStatus.COMPLETED
    assert streamed.started_at == "2026-12-21T18:00:06+00:00"
    assert streamed.ended_at == "2026-12-21T18:00:35+00:00"
    assert skewed is not None
    assert skewed.started_at == "2026-12-21T18:00:40+00:00"
    assert skewed.ended_at is None
    assert upgraded is not None
    assert upgraded.started_at == "2026-12-21T18:01:00+00:00"
    assert upgraded.ended_at == "2026-12-21T18:01:12+00:00"
