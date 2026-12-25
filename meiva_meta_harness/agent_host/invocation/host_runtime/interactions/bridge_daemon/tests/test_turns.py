"""An attached session's turns land in the same turn record as managed turns."""

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.arp.events import (
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
    read_bridge_background,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import read_open_turn
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


class _Session:
    """One attached session pushing events in order."""

    def __init__(self, root: Path, provider: str) -> None:
        node = HostLocalNode(
            root, root / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
        )
        (root / str(AGENT)).mkdir()
        self.writes = HostLocalWrites(node, lambda _origin, _agent: True, _NoWake())
        self.writes.activate(AGENT)
        record_hosted(node.host_db, AGENT)
        self.binding = BridgeBinding.model_validate(
            {
                "agent_uuid": AGENT,
                "binding_id": "a" * 32,
                "provider": provider,
                "native_session_id": "session-1",
            }
        )
        self.sent: list[BridgePayload] = []

    def push(self, *payloads: BridgePayload) -> None:
        self.sent += payloads
        self.resend(payloads)

    def resend(self, batch: Sequence[BridgePayload]) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            apply_events(conn, self.binding, batch)

    def turns(self) -> list[object]:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return list(
                object_sequence(
                    conn.execute(
                        "SELECT turn_key, status, started_at, ended_at FROM host_projected_turns "
                        "ORDER BY turn_key"
                    ).fetchall()
                )
            )

    def open_turn_id(self) -> str | None:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            current = read_open_turn(conn)
        return None if current is None else current.provider_turn_id

    def last_activity(self) -> datetime | None:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return read_last_activity(conn)


def _at(second: int) -> str:
    return f"2026-12-21T10:00:{second:02d}+00:00"


def _item(turn: str, second: int) -> BridgeProjection:
    item_id = f"{turn}-{second}"
    return BridgeProjection(
        provider_turn_id=turn,
        provider_item_id=item_id,
        follows=None,
        item=TimelineItem(
            item_id=item_id, kind="assistant_message", payload=item_id, created_at=_at(second)
        ),
    )


def _completed(turn: str, *, is_error: bool = False) -> BridgeArp:
    return BridgeArp(
        event=TurnCompleted(
            turn_id=turn,
            session_id="session-1",
            text="",
            subtype="success",
            is_error=is_error,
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


def _started(turn: str) -> BridgeArp:
    return BridgeArp(event=TurnStarted(turn, TurnOrigin.HARNESS, (), 1, provider_turn_id=turn))


def _key(turn: str, provider: str) -> str:
    return f"{provider}:session-1:{turn}"


def test_codex_turn_events_record_one_turn_across_a_resend(tmp_path: Path) -> None:
    session = _Session(tmp_path, "codex")
    session.push(_started("t1"), _item("t1", 1), _item("t1", 5))
    assert session.open_turn_id() == "t1"
    assert session.turns() == []
    assert session.last_activity() == datetime(2026, 12, 21, 10, 0, 5, tzinfo=UTC)

    session.push(_completed("t1"))
    recorded = [(_key("t1", "codex"), "completed", _at(1), _at(5))]
    assert session.turns() == recorded
    assert session.open_turn_id() is None

    session.resend(session.sent)
    assert session.turns() == recorded
    assert session.open_turn_id() is None


def test_a_failed_codex_turn_adds_no_note_to_the_provider_timeline(tmp_path: Path) -> None:
    session = _Session(tmp_path, "codex")
    session.push(_started("t1"), _item("t1", 1), _completed("t1", is_error=True))
    assert session.turns() == [(_key("t1", "codex"), "failed", _at(1), _at(1))]
    with session.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = list(
            object_sequence(
                conn.execute(
                    "SELECT failure_detail FROM host_projected_turns WHERE turn_key = ?",
                    (_key("t1", "codex"),),
                ).fetchall()
            )
        )
        assert len(rows) == 1
        match rows[0]:
            case (str() as detail,):
                assert "codex" in detail
            case other:
                raise AssertionError(f"Expected non-empty failure_detail, got {other!r}")
        notes = conn.execute("SELECT count(*) FROM timeline_items WHERE kind = 'system_note'")
        assert notes.fetchone() == (0,)


def test_failed_bridge_turn_events_record_masked_failure_details(tmp_path: Path) -> None:
    session = _Session(tmp_path, "claude_code")
    session.push(
        _started("t-err"),
        BridgeArp(
            event=TurnCompleted(
                turn_id="t-err",
                session_id="session-1",
                text="",
                subtype="success",
                is_error=True,
                interrupted=False,
                stop_reason=None,
                num_turns=1,
                duration_ms=1,
                usage=Usage(),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                errors=("bad key sk-secret123456",),
            )
        ),
        _started("t-code"),
        BridgeArp(
            event=TurnCompleted(
                turn_id="t-code",
                session_id="session-1",
                text="",
                subtype="success",
                is_error=True,
                interrupted=False,
                stop_reason=None,
                num_turns=1,
                duration_ms=1,
                usage=Usage(),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                error_code="authentication_failed",
                api_error_status=401,
            )
        ),
        _started("t-fault"),
        BridgeArp(event=TurnFaulted(turn_id="t-fault", error="crashed with sk-abcdef1234")),
    )
    with session.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        details = dict(
            conn.execute("SELECT turn_key, failure_detail FROM host_projected_turns").fetchall()
        )
    assert details[_key("t-err", "claude_code")] == "bad key ***"
    assert details[_key("t-code", "claude_code")] == "authentication_failed (HTTP 401)"
    assert details[_key("t-fault", "claude_code")] == "crashed with ***"


def test_turns_without_end_events_close_on_the_next_turn_and_on_idle(tmp_path: Path) -> None:
    session = _Session(tmp_path, "claude_code")
    session.push(BridgeStatus(status="running"), _item("p1", 1))
    session.push(_item("p2", 10))
    first = (_key("p1", "claude_code"), "completed", _at(1), _at(1))
    assert session.turns() == [first]
    assert session.open_turn_id() == "p2"

    session.push(BridgeStatus(status="idle"))
    second = (_key("p2", "claude_code"), "completed", _at(10), _at(10))
    assert session.turns() == [first, second]
    assert session.open_turn_id() is None

    # Record items can reach the file after the session already reads idle.
    session.push(_item("p2", 12))
    assert session.turns() == [first, (*second[:3], _at(12))]
    assert session.open_turn_id() is None


def test_a_reread_record_does_not_reopen_an_older_turn(tmp_path: Path) -> None:
    session = _Session(tmp_path, "claude_code")
    session.push(BridgeStatus(status="running"), _item("p3", 30))

    # A restarted Bridge reads from the start and can name a turn that was never recorded.
    session.push(_item("p2", 10), _item("p3", 31))
    assert session.open_turn_id() == "p3"
    assert session.turns() == [(_key("p2", "claude_code"), "completed", _at(10), _at(10))]


def test_a_session_that_disappears_leaves_an_interrupted_turn(tmp_path: Path) -> None:
    session = _Session(tmp_path, "antigravity")
    session.push(_item("p1", 1), BridgeStatus(status="unavailable"))
    assert session.turns() == [(_key("p1", "antigravity"), "interrupted", _at(1), _at(1))]
    assert session.open_turn_id() is None


def test_reported_background_work_is_stored_with_the_status(tmp_path: Path) -> None:
    session = _Session(tmp_path, "codex")
    work = BridgeBackgroundItem(kind="command", description="dev server", item_id="c1")

    def stored() -> list[str]:
        with session.writes.read_agent(AGENT) as conn:
            return [item.description for item in read_bridge_background(conn, "a" * 32)]

    session.push(BridgeStatus(status="idle", background_items=[work]))
    assert stored() == ["dev server"]
    session.push(BridgeStatus(status="unavailable", background_items=[work]))
    assert stored() == []


def test_a_turn_of_the_next_session_is_not_the_open_one_of_the_same_name(tmp_path: Path) -> None:
    session = _Session(tmp_path, "antigravity")
    session.push(_item("agy:0", 1))
    session.binding = session.binding.model_copy(update={"native_session_id": "session-2"})
    session.push(_item("agy:0", 20))
    with session.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        current = read_open_turn(conn)
    assert current is not None
    assert (current.session_id, current.started_at) == ("session-2", _at(20))


def test_an_end_counts_while_the_last_session_left_a_turn_of_the_same_name(tmp_path: Path) -> None:
    session = _Session(tmp_path, "antigravity")
    session.push(_item("agy:0", 1))
    session.binding = session.binding.model_copy(update={"native_session_id": "session-2"})
    session.push(BridgeStatus(status="idle"))
    assert session.turns() == [], "nothing says how the turn of the last session ended"
    session.push(_completed("agy:0"))
    with session.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        current = read_open_turn(conn)
    assert current is not None and current.session_id == "session-1"
    assert [turn[0] for turn in session.turns() if isinstance(turn, tuple)] == [
        "antigravity:session-2:agy:0"
    ]


def test_an_older_turn_is_over_while_the_last_session_left_one_of_its_name(tmp_path: Path) -> None:
    session = _Session(tmp_path, "antigravity")
    session.push(_item("agy:0", 1))
    session.binding = session.binding.model_copy(update={"native_session_id": "session-2"})
    session.push(BridgeArp(event=TurnStarted("agy:1", TurnOrigin.HARNESS, (), 1)))
    session.push(_item("agy:1", 30), _completed("agy:1"))
    session.binding = session.binding.model_copy(update={"native_session_id": "session-1"})
    session.push(_item("agy:2", 40))
    session.binding = session.binding.model_copy(update={"native_session_id": "session-2"})
    session.push(_item("agy:2", 20))
    assert session.open_turn_id() == "agy:2"
    assert ("antigravity:session-2:agy:2", "completed", _at(20), _at(20)) in session.turns()
