"""The one System Note of a stop: what it interrupted and which background work it ended.

Every stop follows one rule, whatever the harness and however the Host ended: a turn that a stop
cut short after it had read its input gets one note, and that input is never replayed. When the
record cannot be read, the note says that the input may still come.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.host.boundary.untyped import object_of
from base.lm.system_note import wrap_system_note
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    StopCause,
    TurnStop,
    drop_stopped_turn,
    read_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import (
    is_stopped,
    named_inputs,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    NotShown,
    show,
    show_notice,
)
from meiva_meta_harness.domain.inbox import sqlite_store
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    Insert,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.host_write import decide_inbound as _decide_inbound
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite

_PRINCIPAL = OriginPrincipal("system")
_TURN_KEY = "host-restart-interrupted:"
_WORK_KEY = "host-session-stop:"
_ENDED_ITEM = "stop-notes-ended:"
# meiva:note
# Each note starts a turn, and a turn can be what ends the Host. After this many notes with no
# completed turn between them the Agent stays idle, and its timeline says so.
MAX_STOP_NOTES_IN_A_ROW = 3
_TOOL_CALL_CHARS = 500

_CAUSES = {
    StopCause.RESTART: "The host restarted and stopped your work at {at}.",
    StopCause.DEPLOY: "The host restarted for a deploy and stopped your work at {at}.",
    StopCause.CRASH: (
        "The host ended without a clean stop (a crash, a kill or a power loss). The last recorded "
        "activity of your turn was at {at}."
    ),
    StopCause.SESSION: "Your harness session ended at {at} while you were working.",
}


def is_stop_note(fact: HostInboundFact) -> bool:
    receipt = fact.receipt
    return receipt.principal == _PRINCIPAL and receipt.operation_key.value.startswith(
        (_TURN_KEY, _WORK_KEY)
    )


def _shown_time(at: str) -> str:
    return datetime.fromisoformat(at).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _cut(text: str) -> str:
    return text if len(text) <= _TOOL_CALL_CHARS else f"{text[:_TOOL_CALL_CHARS]}…"


def _tool_call_text(conn: Connection, turn: OpenTurn) -> str | None:
    """What the timeline says of the last tool call. The note is due whatever it says."""
    call = show(conn, "the last tool call of a stopped turn", lambda: _last_tool_call(conn, turn))
    if isinstance(call, NotShown):
        return (
            "Your last recorded tool call could not be read, so the host cannot name it. Check "
            "what your last calls did before you repeat one."
        )
    return call


def _last_tool_call(conn: Connection, turn: OpenTurn) -> str | None:
    """The newest tool call the timeline holds for `turn`, and what is recorded of its result.

    The status of a call row says that the call was written, not that it ran.
    """
    row = object_of(
        conn.execute(
            """
            SELECT c.source, c.payload, COALESCE(c.started_at, c.created_at), o.payload
            FROM timeline_items c LEFT JOIN timeline_items o
                ON o.item_id = 'tool_call_output:' || substr(c.item_id, length('tool_call:') + 1)
                AND o.status != 'streaming'
            WHERE c.kind = 'tool_call' ORDER BY c.seq DESC LIMIT 1
            """
        ).fetchone
    )
    match row:
        case (
            (str() | None) as source,
            str() as payload,
            str() as at,
            (str() | None) as result,
        ):
            pass
        case _:
            return None
    if turn.started_at is None or datetime.fromisoformat(at) < datetime.fromisoformat(
        turn.started_at
    ):
        return None
    # The timeline leaves out the name `execute_code`; for the Meiva Harness it names the SDK
    # method the code called instead.
    tool = source if source and turn.harness != "meiva" else "execute_code"
    call = (
        f"Your last recorded tool call was {tool}, started at {_shown_time(at)}:\n\n{_cut(payload)}"
    )
    if result is None:
        return (
            f"{call}\n\nNo result was recorded. It may have done all, part or none of its work. "
            "Check before you repeat it."
        )
    return (
        f"{call}\n\nIts recorded result begins:\n\n{_cut(result)}\n\nIf the stop cut the call off, "
        "it may have done only part of its work. Check before you repeat it."
    )


def _note_text(
    stop: TurnStop,
    *,
    interrupted: tuple[int, ...],
    undecided: Collection[int],
    earlier: int,
    tool_call: str | None,
    lost: tuple[str, ...],
) -> str:
    parts = [_CAUSES[stop.cause].format(at=_shown_time(stop.at))]
    if read := tuple(item for item in interrupted if item not in undecided):
        inputs = "input" if len(read) == 1 else "inputs"
        parts.append(
            f"You were working on {named_inputs(read)}. That turn was interrupted and its "
            f"{inputs} will not be replayed."
        )
    if unclear := tuple(item for item in interrupted if item in undecided):
        parts.append(
            f"A turn was starting or running for {named_inputs(unclear)}. The harness record cannot "
            "be read now, so the host cannot tell whether you got that. What you did not get will "
            "be delivered once the record can be read."
        )
    if interrupted and earlier:
        parts.append(
            f"This is note {earlier + 1} of at most {MAX_STOP_NOTES_IN_A_ROW} in a row; no turn has "
            "completed since the first."
        )
    if tool_call is not None:
        parts.append(tool_call)
    if lost:
        listed = "\n".join(f"- {item}" for item in lost)
        parts.append(
            "Background work that was still running stopped, and nothing will report back from "
            f"it:\n\n{listed}"
        )
    else:
        parts.append(
            "Background commands may still be running or may have stopped. Check before you start "
            "one again."
        )
    parts.append(
        "Check the state of what you were doing, decide whether it still needs doing, and tell the "
        "user if it matters."
    )
    return wrap_system_note("\n\n".join(parts))


def _interrupted_inputs(
    conn: Connection, taken: Collection[int], held: Collection[int], open_ones: Collection[int]
) -> tuple[int, ...]:
    """The inputs that a turn had `taken` or the session `held`, and that are not answered.

    A closed turn says so. Of the `open_ones` the record does not tell, so only a turn can."""

    def interrupted(inbox_id: int) -> bool:
        if is_stopped(conn, inbox_id):
            return False
        closed = read_projected_turn_for_inbox(conn, inbox_id)
        if closed is None:
            return inbox_id in open_ones and inbox_id in taken
        return closed.status is ProjectedTurnStatus.INTERRUPTED

    return tuple(inbox_id for inbox_id in sorted({*taken, *held}) if interrupted(inbox_id))


def _notes_since_a_completed_turn(conn: Connection) -> int:
    row = object_of(
        conn.execute(
            """
            SELECT COUNT(*) FROM host_inbox
            WHERE principal = ? AND operation_key GLOB ? AND id > (
                SELECT COALESCE(MAX(i.inbox_id), 0) FROM host_projected_turn_inputs i
                JOIN host_projected_turns t ON t.turn_key = i.turn_key
                WHERE t.status = 'completed'
            )
            """,
            (_PRINCIPAL.value, f"{_TURN_KEY}*"),
        ).fetchone
    )
    match row:
        case (int() as count,):
            return count
        case _:
            raise ValueError("Malformed stop note count")


def _say_the_agent_stays_idle(conn: Connection, inputs: tuple[int, ...], at: str) -> None:
    _ = show_notice(
        conn,
        TimelineItemWrite(
            item_id=f"{_ENDED_ITEM}{inputs[0]}",
            kind=TimelineItemKind.SYSTEM_NOTE,
            status=TimelineItemStatus.FAILED,
            note_type="platform_notice",
            source="status:failed",
            show_timestamp=True,
            payload=(
                f"This Agent's work was interrupted {MAX_STOP_NOTES_IN_A_ROW + 1} times in a row "
                f"without a completed turn, the last time on {named_inputs(inputs)}, so it was not "
                "started again. Send a message to continue."
            ),
            created_at=at,
        ),
    )


def settle_stop(
    conn: Connection,
    agent: UUID,
    stop: TurnStop,
    *,
    uncertain: Collection[int],
    undecided: Collection[int] = (),
    held: Collection[int] = (),
    lost: tuple[str, ...] = (),
) -> tuple[int, ...]:
    """Queue the note a stop owes the Agent, and drop the stopped turn it was owed for.

    `uncertain` are the inputs whose outcome the record does not tell, and `undecided` those that
    wait for a readable record. `held` are the inputs the session held when the stop began: it may
    have read one in a turn that it did not report. `lost` is the background work the stop ended.
    Returns the inputs that the note, or the end of the notes, names.
    """
    turn = read_open_turn(conn)
    stopped = turn if turn is not None and turn.stop is not None else None
    stop = stop if stopped is None or stopped.stop is None else stopped.stop
    taken = () if stopped is None else stopped.inbox_ids
    interrupted = _interrupted_inputs(conn, taken, held, {*uncertain, *undecided})
    drop_stopped_turn(conn)
    if not interrupted and not lost:
        return ()
    earlier = _notes_since_a_completed_turn(conn)
    if interrupted and earlier >= MAX_STOP_NOTES_IN_A_ROW:
        _say_the_agent_stays_idle(conn, interrupted, stop.at)
        return interrupted
    # An input that was undecided can be delivered and stopped again, and then gets another note.
    operation = f"{_TURN_KEY}{interrupted[0]}:{stop.at}" if interrupted else f"{_WORK_KEY}{stop.at}"
    request = InboundRequest(
        agent=agent,
        principal=_PRINCIPAL,
        operation_key=OperationKey(operation),
        kind=InboxKind.SYSTEM_NOTICE,
        content=_note_text(
            stop,
            interrupted=interrupted,
            undecided=undecided,
            earlier=earlier,
            tool_call=None if stopped is None else _tool_call_text(conn, stopped),
            lost=lost,
        ),
    )
    receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
    decision = _decide_inbound(receipt, request)
    if isinstance(decision, Insert):
        _ = sqlite_store.insert_inbound(conn, request, digest=decision.digest)
    return interrupted
