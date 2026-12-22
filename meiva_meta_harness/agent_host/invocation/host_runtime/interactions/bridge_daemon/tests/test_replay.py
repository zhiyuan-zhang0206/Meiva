"""The Bridge may send any payload again: each kind leaves the Host as one send does."""

from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
    BridgeUsage,
)
from base.api_contracts.harness.arp.events import TurnCompleted, TurnOrigin, TurnStarted, Usage
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_SCOPE = BridgeBinding(
    agent_uuid=AGENT, binding_id="a" * 32, provider="codex", native_session_id="thread-1"
)
_TABLES = (
    "timeline_items",
    "timeline_meta",
    "host_projected_turns",
    "host_open_turn",
    "host_llm_usage_ledger",
    "host_bridge_status",
    "host_client_inbox_ack",
)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(root: Path) -> HostLocalWrites:
    node = HostLocalNode(
        root, root / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (root / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _NoWake())
    writes.activate(AGENT)
    record_local(node.host_db, node.local_node, AGENT)
    return writes


def _records(writes: HostLocalWrites) -> dict[str, list[object]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return {
            table: list(object_sequence(conn.execute(f"SELECT * FROM {table}").fetchall()))  # noqa: S608 -- fixed names
            for table in _TABLES
        }


def _item(item_id: str, kind: str, **fields: object) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id="t1",
        provider_item_id=item_id,
        item=TimelineItem.model_validate(
            {"item_id": item_id, "kind": kind, "payload": item_id, **fields}
        ),
    )


_STARTED = BridgeArp(event=TurnStarted("t1", TurnOrigin.HARNESS, (), 0, provider_turn_id="t1"))
_COMPLETED = BridgeArp(
    event=TurnCompleted(
        turn_id="t1",
        session_id="thread-1",
        text="",
        subtype="success",
        is_error=False,
        interrupted=False,
        stop_reason=None,
        num_turns=1,
        duration_ms=1,
        usage=Usage(),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
    )
)
_USAGE = BridgeUsage(
    call_id="codex:thread-1:r1",
    occurred_at="2026-12-21T10:00:00+00:00",
    model="gpt-5",
    input_tokens=10,
    output_tokens=2,
)
_STATUS = BridgeStatus(
    status="running",
    background_items=[BridgeBackgroundItem(kind="command", description="server", item_id="c1")],
)


@pytest.mark.parametrize(
    "batch",
    [
        pytest.param([_item("reply", "assistant_message")], id="item-without-times"),
        pytest.param(
            [_item("call", "tool_call", started_at="2026-12-21T10:00:00+00:00")], id="timed-item"
        ),
        pytest.param([_USAGE], id="usage"),
        pytest.param([_STATUS], id="running-status"),
        pytest.param([_STARTED], id="turn-start"),
        pytest.param([_STARTED, _item("reply", "assistant_message"), _COMPLETED], id="turn"),
        pytest.param([_item("reply", "assistant_message"), BridgeStatus(status="idle")], id="idle"),
    ],
)
def test_a_repeated_payload_changes_nothing(tmp_path: Path, batch: list[BridgePayload]) -> None:
    writes = _writes(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = apply_events(conn, _SCOPE, batch)
    once = _records(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = apply_events(conn, _SCOPE, batch)
    assert _records(writes) == once


def test_a_repeated_delivered_input_changes_nothing(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    receipt = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("user"), OperationKey("op"), InboxKind.USER, "hi")
    ).receipt
    recorded = _item("input", "user_message").model_copy(
        update={"input_key": receipt.inbox_operation_id}
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = apply_events(conn, _SCOPE, [recorded])
    once = _records(writes)
    assert len(once["host_client_inbox_ack"]) == 1
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = apply_events(conn, _SCOPE, [recorded])
    assert _records(writes) == once


def test_an_older_streaming_copy_does_not_reopen_a_finished_item(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    batch = [
        _item("thought", "reasoning", activity_pending=True, payload="par"),
        _item("thought", "reasoning", payload="partial and complete"),
    ]
    for _attempt in range(2):
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = apply_events(conn, _SCOPE, batch)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute("SELECT status, payload FROM timeline_items").fetchall()
    assert rows == [("completed", "partial and complete")]
