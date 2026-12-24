"""The Bridge may send any payload again: each kind leaves the Host as one send does, and shows
what the timeline refused before.

The faults are triggers inside `agent.db`, so SQLite itself refuses the write."""

from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBinding,
    BridgePayload,
    BridgeProjection,
)
from base.api_contracts.harness.arp.events import TurnCompleted, TurnOrigin, TurnStarted, Usage
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
    turn_to_read_from,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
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
    record_hosted(node.host_db, AGENT)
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


@pytest.mark.parametrize(
    "batch",
    [
        pytest.param(
            [_item("call", "tool_call", started_at="2026-12-21T10:00:00+00:00")], id="timed-item"
        ),
        pytest.param([_STARTED], id="turn-start"),
        pytest.param([_STARTED, _item("reply", "assistant_message"), _COMPLETED], id="turn"),
    ],
)
def test_a_repeated_payload_changes_nothing(tmp_path: Path, batch: list[BridgePayload]) -> None:
    writes = _writes(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, _SCOPE, batch)
    once = _records(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, _SCOPE, batch)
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
        apply_events(conn, _SCOPE, [recorded])
    once = _records(writes)
    assert len(once["host_client_inbox_ack"]) == 1
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, _SCOPE, [recorded])
    assert _records(writes) == once


def test_an_older_streaming_copy_does_not_reopen_a_finished_item(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    batch = [
        _item("thought", "reasoning", activity_pending=True, payload="par"),
        _item("thought", "reasoning", payload="partial and complete"),
    ]
    for _attempt in range(2):
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            apply_events(conn, _SCOPE, batch)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute("SELECT status, payload FROM timeline_items").fetchall()
    assert rows == [("completed", "partial and complete")]


def _refuse(writes: HostLocalWrites, table: str, condition: str, *, on: str = "INSERT") -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            f"CREATE TRIGGER refused BEFORE {on} ON {table} WHEN {condition} "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )


def _apply(writes: HostLocalWrites, *batch: BridgePayload) -> str | None:
    """Apply a batch; the turn that a Bridge would read from after it."""
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, _SCOPE, batch)
        return turn_to_read_from(conn, _SCOPE)


def _accept_writes(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TRIGGER refused")


def _shown(writes: HostLocalWrites) -> list[object]:
    """The rows in order, without the notes that clients hide."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return conn.execute(
            "SELECT payload, status FROM timeline_items WHERE source IS NOT 'now_shown' ORDER BY seq"
        ).fetchall()


_MISSING = (
    "Part of this turn is not shown yet. It is saved and will appear after the Bridge restarts."
)


def test_an_item_the_timeline_refuses_holds_up_nothing_and_is_shown_by_a_replay(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path)
    first = [_STARTED, _item("thought", "reasoning"), _item("reply", "assistant_message")]
    later = _item("later", "assistant_message").model_copy(update={"provider_turn_id": "t2"})
    _refuse(writes, "timeline_items", "NEW.kind = 'reasoning'")

    _ = _apply(writes, *first, _COMPLETED)
    # A Bridge that starts again reads all that this session did here, not only the newest turn.
    assert _apply(writes, later) == "t1"
    assert _shown(writes) == [
        (_MISSING, "interrupted"),
        ("reply", "completed"),
        ("later", "completed"),
    ]
    [(turn_status,)] = _statuses(writes)
    assert turn_status == "completed"

    _accept_writes(writes)
    _ = _apply(writes, *first, _COMPLETED, later)
    assert _shown(writes) == [
        ("thought", "completed"),
        ("reply", "completed"),
        ("later", "completed"),
    ]
    once = _records(writes)
    _ = _apply(writes, *first, _COMPLETED, later)
    assert _records(writes) == once


def test_an_item_is_shown_by_a_replay_when_not_even_its_note_could_be_written(
    tmp_path: Path,
) -> None:
    """Then nothing on the timeline says that it is missing, and later turns are there."""
    writes = _writes(tmp_path)
    first = [
        _STARTED,
        _item("thought", "reasoning", created_at="2026-12-21T10:00:00+00:00"),
        _item("reply", "assistant_message", created_at="2026-12-21T10:01:00+00:00"),
        _COMPLETED,
    ]
    later = _item("later", "assistant_message", created_at="2026-12-21T10:02:00+00:00").model_copy(
        update={"provider_turn_id": "t2"}
    )
    _refuse(writes, "timeline_items", "NEW.item_id LIKE '%:t1:%'")
    assert _apply(writes, *first, later) == "t1"
    assert _shown(writes) == [("later", "completed")]

    _accept_writes(writes)
    assert _apply(writes, *first, later) == "t1"
    assert _shown(writes) == [
        ("thought", "completed"),
        ("reply", "completed"),
        ("later", "completed"),
    ]


def test_a_bridge_reads_only_the_turns_of_its_own_session(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    earlier = _SCOPE.model_copy(update={"native_session_id": "thread-0"})
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, earlier, [_item("before", "assistant_message")])
        assert turn_to_read_from(conn, _SCOPE) is None
        # The first turn of a session counts from its start, before it is closed.
        assert turn_to_read_from(conn, earlier) == "t1"
    second = _item("reply", "assistant_message").model_copy(update={"provider_turn_id": "t2"})
    assert _apply(writes, second) == "t2"
    third = second.model_copy(update={"provider_turn_id": "t3"})
    fourth = second.model_copy(update={"provider_turn_id": "t4"})
    assert _apply(writes, third, fourth) == "t2"


def _statuses(writes: HostLocalWrites) -> list[tuple[str]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return conn.execute(
            "SELECT status FROM host_projected_turns WHERE turn_key LIKE '%t1%'"
        ).fetchall()


def test_an_input_is_acknowledged_when_its_row_cannot_change(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    receipt = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("user"), OperationKey("op"), InboxKind.USER, "hi")
    ).receipt
    recorded = _item("input", "user_message").model_copy(
        update={"input_key": receipt.inbox_operation_id}
    )
    _refuse(writes, "timeline_items", "OLD.inbox_id IS NOT NULL", on="UPDATE")
    _ = _apply(writes, recorded)
    assert len(_records(writes)["host_client_inbox_ack"]) == 1
    assert _shown(writes) == [("hi", "pending"), (_MISSING, "interrupted")]

    _accept_writes(writes)
    _ = _apply(writes, recorded)
    assert _shown(writes) == [("hi", "completed")]


@pytest.mark.parametrize("table", ["host_open_turn", "host_client_inbox_ack"])
def test_an_event_whose_record_cannot_be_written_is_refused(tmp_path: Path, table: str) -> None:
    """Only the timeline may fail quietly: the Bridge sends again what decides a turn or an input."""
    writes = _writes(tmp_path)
    receipt = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("user"), OperationKey("op"), InboxKind.USER, "hi")
    ).receipt
    recorded = _item("input", "user_message").model_copy(
        update={"input_key": receipt.inbox_operation_id}
    )
    _refuse(writes, table, "1")
    with pytest.raises(BridgeRequestError) as refused:
        _ = _apply(writes, recorded)
    assert refused.value.code == "event_rejected"
    assert _shown(writes) == [("hi", "pending")]
