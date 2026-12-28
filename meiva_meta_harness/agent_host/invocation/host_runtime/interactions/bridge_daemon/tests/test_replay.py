"""The Bridge may send any payload again: each kind leaves the Host as one send does, and shows
what the timeline refused before.

The faults are triggers inside `agent.db`, so SQLite itself refuses the write."""

from itertools import product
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
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.tests.record_order_fixture import (
    in_order,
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


def _item(item_id: str, kind: str, *, turn: str = "t1", **fields: object) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn,
        provider_item_id=item_id,
        follows=None,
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


def _send(writes: HostLocalWrites, *batch: BridgePayload) -> str | None:
    """Apply a batch; the turn that a Bridge would read from after it."""
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, _SCOPE, batch)
        return turn_to_read_from(conn, _SCOPE)


def _apply(writes: HostLocalWrites, *record: BridgePayload) -> str | None:
    """Send a record as a Bridge does that reads it from the start."""
    return _send(writes, *in_order(record))


def _accept_writes(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TRIGGER refused")


def _shown(writes: HostLocalWrites) -> list[tuple[str, str]]:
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
    later = _item("later", "assistant_message", turn="t2")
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
    later = _item("later", "assistant_message", turn="t2", created_at="2026-12-21T10:02:00+00:00")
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


_TIMES = {
    "in order": ("10:00", "10:01", "10:02", "10:03", "10:04"),
    "equal": ("10:00", "10:00", "10:00", "10:00", "10:00"),
    "missing": (None, None, None, None, None),
}


@pytest.mark.parametrize("times", _TIMES.values(), ids=_TIMES)
@pytest.mark.parametrize("lacking", ["asked", "thought", "reply"])
def test_a_replayed_item_goes_where_the_record_has_it(
    tmp_path: Path, lacking: str, times: tuple[str | None, ...]
) -> None:
    """Not even a note says that it is missing. The order of the record places it, not its time."""
    writes = _writes(tmp_path)
    at = [None if time is None else f"2026-12-21T{time}:00+00:00" for time in times]
    first = [
        _STARTED,
        _item("asked", "user_message", created_at=at[0]),
        _item("thought", "reasoning", created_at=at[1]),
        _item("reply", "assistant_message", created_at=at[2]),
        _COMPLETED,
    ]
    later = [
        _item("later", "assistant_message", turn="t2", created_at=at[3]),
        _item("last", "assistant_message", turn="t3", created_at=at[4]),
    ]
    names = ("asked", "thought", "reply", "later", "last")
    _refuse(writes, "timeline_items", f"NEW.item_id LIKE '%:t1:{lacking}%'")
    _ = _apply(writes, *first, *later)
    assert _shown(writes) == [(name, "completed") for name in names if name != lacking]

    _accept_writes(writes)
    _ = _apply(writes, *first, *later)
    assert _shown(writes) == [(name, "completed") for name in names]
    once = _records(writes)
    _ = _apply(writes, *first, *later)
    assert _records(writes) == once


_RECORD = (
    _item("before", "assistant_message", turn="t0"),
    _item("asked", "user_message"),
    _item("thought", "reasoning"),
    _item("call", "tool_call"),
    _item("reply", "assistant_message"),
    _item("later", "assistant_message", turn="t2"),
)
_PARTS = ("asked", "thought", "call", "reply")


@pytest.mark.parametrize(
    "outcomes", tuple(product(("shown", "noted", "nothing"), repeat=len(_PARTS)))
)
def test_a_replay_restores_the_record_whatever_was_refused(
    tmp_path: Path, outcomes: tuple[str, ...]
) -> None:
    """Of each item of a turn its row was written, or only the note that it is missing, or neither."""
    writes = _writes(tmp_path)
    refused = [
        f"NEW.item_id GLOB '*:t1:{part}{suffix}'"
        for part, outcome in zip(_PARTS, outcomes, strict=True)
        for suffix in {"shown": (), "noted": ("",), "nothing": ("", ":not-shown")}[outcome]
    ]
    _refuse(writes, "timeline_items", " OR ".join(refused) or "0")
    _ = _apply(writes, *_RECORD)
    parts = [
        part if outcome == "shown" else _MISSING
        for part, outcome in zip(_PARTS, outcomes, strict=True)
        if outcome != "nothing"
    ]
    assert [payload for payload, _status in _shown(writes)] == ["before", *parts, "later"]

    _accept_writes(writes)
    _ = _apply(writes, *_RECORD)
    # `_shown` leaves out what clients hide, so this also says that no note is left.
    assert [payload for payload, _status in _shown(writes)] == ["before", *_PARTS, "later"]
    once = _records(writes)
    _ = _apply(writes, *_RECORD)
    assert _records(writes) == once


def test_a_replayed_item_goes_before_the_input_that_was_joined_after_it(tmp_path: Path) -> None:
    """The row of that input is older than its turn, and only its source names the Bridge."""
    writes = _writes(tmp_path)
    receipt = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("user"), OperationKey("op"), InboxKind.USER, "asked")
    ).receipt
    record = [
        _item("before", "assistant_message", turn="t0"),
        _item("reply", "assistant_message"),
        _item("asked", "user_message", turn="t2").model_copy(
            update={"input_key": receipt.inbox_operation_id}
        ),
        _item("later", "assistant_message", turn="t2"),
    ]
    _refuse(writes, "timeline_items", "NEW.item_id GLOB '*:t1:reply*'")
    _ = _apply(writes, *record)
    assert [payload for payload, _status in _shown(writes)] == ["before", "asked", "later"]

    _accept_writes(writes)
    _ = _apply(writes, *record)
    shown = [payload for payload, _status in _shown(writes)]
    assert shown == ["before", "reply", "asked", "later"]


def test_a_turn_that_is_first_read_after_later_ones_goes_before_them(tmp_path: Path) -> None:
    """A newer release can read a kind of turn that an older one passed over."""
    writes = _writes(tmp_path)
    earlier, *later = [
        _item(name, "assistant_message", turn=turn, created_at=f"2026-12-21T10:0{turn[1]}:00+00:00")
        for name, turn in (("earlier", "t1"), ("later", "t2"), ("last", "t3"))
    ]
    _ = _apply(writes, *later)
    _ = _apply(writes, earlier, *later)
    assert [payload for payload, _status in _shown(writes)] == ["earlier", "later", "last"]


def test_an_item_that_is_refused_again_does_not_misplace_the_next(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    record = [
        _item(name, kind)
        for name, kind in (
            ("asked", "user_message"),
            ("thought", "reasoning"),
            ("aside", "assistant_message"),
            ("reply", "assistant_message"),
        )
    ]
    _refuse(writes, "timeline_items", "NEW.item_id GLOB '*:t1:thought*' OR NEW.payload = 'aside'")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "CREATE TRIGGER no_note BEFORE INSERT ON timeline_items "
            "WHEN NEW.item_id GLOB '*:not-shown' BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    _ = _apply(writes, *record)
    assert _shown(writes) == [("asked", "completed"), ("reply", "completed")]

    _accept_writes(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TRIGGER no_note")
    _refuse(writes, "timeline_items", "NEW.kind = 'reasoning'")
    _ = _apply(writes, *record)
    assert _shown(writes) == [
        ("asked", "completed"),
        (_MISSING, "interrupted"),
        ("aside", "completed"),
        ("reply", "completed"),
    ]


def test_an_update_of_an_earlier_step_does_not_place_a_new_one(tmp_path: Path) -> None:
    """Two calls run at once: the first ends after the second began, maybe in the same batch."""
    writes = _writes(tmp_path)
    running, second = in_order(
        [
            _item("first", "tool_call_output", activity_pending=True),
            _item("second", "tool_call_output", activity_pending=True),
        ]
    )
    _ = _send(writes, running)
    _ = _send(writes, second, _item("first", "tool_call_output"))
    assert _shown(writes) == [("first", "completed"), ("second", "streaming")]


def test_a_call_read_after_an_output_stands_before_it(tmp_path: Path) -> None:
    """Each output names its call, and a second reading changes nothing."""
    writes = _writes(tmp_path)
    one, two = _item("one", "tool_call"), _item("two", "tool_call")
    two = two.model_copy(update={"follows": one.ref})
    out_one = _item("out-one", "tool_call_output").model_copy(
        update={"follows": one.ref, "output_of": one.ref}
    )
    out_two = _item("out-two", "tool_call_output").model_copy(
        update={"follows": out_one.ref, "output_of": two.ref}
    )
    record = (one, out_one, two, out_two)
    _ = _send(writes, *record)
    once = _records(writes)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT payload, parent_item_id FROM timeline_items ORDER BY seq"
            ).fetchall()
        )
    prefix = f"br:{_SCOPE.binding_id}:t1:"
    assert rows == [
        ("one", None),
        ("two", None),
        ("out-one", f"{prefix}one"),
        ("out-two", f"{prefix}two"),
    ]
    _ = _send(writes, *record)
    assert _records(writes) == once


def test_an_input_that_is_joined_by_a_replay_stands_before_its_reply(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    receipt = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("user"), OperationKey("op"), InboxKind.USER, "hi")
    ).receipt
    # It waited while an earlier turn still ran.
    record = [
        _item("before", "assistant_message", turn="t0"),
        _item("input", "user_message").model_copy(update={"input_key": receipt.inbox_operation_id}),
        _item("reply", "assistant_message"),
    ]
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for on in ("UPDATE", "INSERT"):
            _ = conn.execute(
                f"CREATE TRIGGER refused_{on} BEFORE {on} ON timeline_items "
                "WHEN NEW.inbox_id IS NOT NULL OR NEW.item_id GLOB '*:not-shown' "
                "BEGIN SELECT RAISE(ABORT, 'refused'); END"
            )
    _ = _apply(writes, *record)
    assert _shown(writes) == [("hi", "pending"), ("before", "completed"), ("reply", "completed")]

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for on in ("UPDATE", "INSERT"):
            _ = conn.execute(f"DROP TRIGGER refused_{on}")
    _ = _apply(writes, *record)
    assert _shown(writes) == [("before", "completed"), ("hi", "completed"), ("reply", "completed")]


def test_a_new_turn_goes_to_the_end_when_the_session_was_away(tmp_path: Path) -> None:
    """Another session worked for the Agent in between."""
    writes = _writes(tmp_path)
    before, after = in_order(
        [_item("before", "assistant_message"), _item("after", "assistant_message", turn="t3")]
    )
    _ = _send(writes, before)
    other = _SCOPE.model_copy(update={"native_session_id": "thread-2", "binding_id": "b" * 32})
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, other, [_item("between", "assistant_message", turn="t2")])
    _ = _send(writes, after)
    assert [payload for payload, _status in _shown(writes)] == ["before", "between", "after"]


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
