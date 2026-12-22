"""An attached session's turns land in the same turn record as managed turns."""

from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeEvent,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.arp.events import TurnCompleted, TurnOrigin, TurnStarted, Usage
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    append_events,
    read_bridge_background,
)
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
        record_local(node.host_db, node.local_node, AGENT)
        self.binding = BridgeBinding.model_validate(
            {
                "agent_uuid": AGENT,
                "binding_id": "a" * 32,
                "generation": 1,
                "provider": provider,
                "native_session_id": "session-1",
            }
        )
        self.sent: list[BridgeEvent] = []

    def push(self, *payloads: BridgePayload) -> None:
        batch = [
            BridgeEvent(
                binding_id=self.binding.binding_id,
                generation=1,
                event_id=f"ev-{seq}",
                seq=seq,
                payload=payload,
            )
            for seq, payload in enumerate(payloads, start=len(self.sent) + 1)
        ]
        self.sent += batch
        self.resend(batch)

    def resend(self, batch: list[BridgeEvent]) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = append_events(conn, self.binding, batch)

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


def _item(turn: str, second: int, position: int | None = None) -> BridgeProjection:
    item_id = f"{turn}-{second}"
    return BridgeProjection(
        provider_turn_id=turn,
        provider_item_id=item_id,
        position=position or second + 1,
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
    # After an outbox rebase the same facts return under new sequence numbers.
    session.push(_started("t1"), _item("t1", 1), _item("t1", 5), _completed("t1"))
    assert session.turns() == recorded
    assert session.open_turn_id() is None


def test_a_failed_codex_turn_adds_no_note_to_the_provider_timeline(tmp_path: Path) -> None:
    session = _Session(tmp_path, "codex")
    session.push(_started("t1"), _item("t1", 1), _completed("t1", is_error=True))
    assert session.turns() == [(_key("t1", "codex"), "failed", _at(1), _at(1))]
    with session.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        notes = conn.execute("SELECT count(*) FROM timeline_items WHERE kind = 'system_note'")
        assert notes.fetchone() == (0,)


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
            return [item.description for item in read_bridge_background(conn, "a" * 32, 1)]

    session.push(BridgeStatus(status="idle", background_items=[work]))
    assert stored() == ["dev server"]
    session.push(BridgeStatus(status="unavailable", background_items=[work]))
    assert stored() == []
