"""Turns of an attached session, written into the same turn record as managed turns.

Codex reports `TurnStarted` and `TurnCompleted`. Claude Code and Antigravity report neither:
their turns are the `provider_turn_id` of the projected record items. A turn without a
reported end closes when the next turn begins, or with the next status that says the session
stopped (`idle` completed it, `unavailable` interrupted it).

A restarted Bridge reads the record from the start, so an item can belong to a turn older than
one already known. Such a turn is history: it is written closed and the open turn stays.

A closed turn is never reopened, so a resent event cannot produce a second turn: it only
extends the closed turn's time span.
"""

from datetime import UTC, datetime
from sqlite3 import Connection

from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeProjection
from base.api_contracts.harness.arp.events import ArpEvent, TurnCompleted, TurnFaulted, TurnStarted
from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    mask_keys,
    provider_failure_detail,
    result_turn_key,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    projected_harness,
    read_open_turn,
    record_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_turn_start,
    read_projected_turn,
    widen_projected_turn,
    write_projected_turn,
)

_FAILURES = {
    ProjectedTurnStatus.COMPLETED: None,
    ProjectedTurnStatus.INTERRUPTED: ProjectedTurnFailure.INTERRUPTED,
    ProjectedTurnStatus.FAILED: ProjectedTurnFailure.PROVIDER_FAILED,
}


def parse_utc(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None


def _bridge_turn(
    binding: BridgeBinding,
    provider_turn_id: str,
    started_at: str | None = None,
    active_at: str | None = None,
) -> OpenTurn:
    harness = projected_harness(binding.provider)
    return OpenTurn(harness, binding.native_session_id, provider_turn_id, started_at, active_at)


def _result(turn: OpenTurn, session_id: str) -> ProjectedTurnResult:
    return ProjectedTurnResult(
        harness=turn.harness, session_id=session_id, provider_turn_id=turn.provider_turn_id
    )


def projected_turn_key(binding: BridgeBinding, provider_turn_id: str) -> str:
    """The key under which the turn is recorded once it is closed."""
    return result_turn_key(
        _result(_bridge_turn(binding, provider_turn_id), binding.native_session_id)
    )


def _completed_failure_detail(event: TurnCompleted) -> str | None:
    errors = "; ".join(item.strip() for item in event.errors if item.strip())
    if errors:
        return errors
    code = event.error_code.strip() if event.error_code is not None else ""
    if code and event.api_error_status is not None:
        return f"{code} (HTTP {event.api_error_status})"
    if code:
        return code
    if event.api_error_status is not None:
        return f"API error (HTTP {event.api_error_status})"
    if event.stop_reason and event.stop_reason.strip():
        return event.stop_reason.strip()
    if event.subtype.strip() and event.subtype.strip() != "success":
        return event.subtype.strip()
    return None


def _close(
    conn: Connection,
    binding: BridgeBinding,
    turn: OpenTurn,
    status: ProjectedTurnStatus,
    *,
    failure_detail: str | None = None,
) -> None:
    """Write `turn` as closed. A close already recorded stands, except an interruption."""
    if turn.session_id != binding.native_session_id:
        return  # A managed turn: its harness record closes it.
    result = _result(turn, binding.native_session_id)
    key = result_turn_key(result)
    existing = read_projected_turn(conn, key)
    if existing is not None and (
        existing.status is not ProjectedTurnStatus.INTERRUPTED
        or status is ProjectedTurnStatus.INTERRUPTED
    ):
        return
    times = [turn.started_at, turn.active_at]
    if existing is not None:
        times = [existing.started_at or turn.started_at, turn.active_at or existing.ended_at]
    resolved_detail = (
        provider_failure_detail(
            turn.harness,
            mask_keys(failure_detail),
            source="bridge_turn_event",
        )
        if status is ProjectedTurnStatus.FAILED
        else None
    )
    _ = write_projected_turn(
        conn,
        ProjectedTurn(
            turn_key=key,
            status=status,
            result=result,
            failure_reason=_FAILURES[status],
            failure_detail=resolved_detail,
            started_at=times[0],
            ended_at=times[1],
            origin="harness",
        ),
    )


def _observe(conn: Connection, binding: BridgeBinding, turn: OpenTurn) -> None:
    """The session is working on `turn`, or its record shows more of it."""
    key = projected_turn_key(binding, turn.provider_turn_id)
    if read_projected_turn(conn, key) is not None:
        widen_projected_turn(conn, key, turn.started_at, turn.active_at)
        return
    current = read_open_turn(conn)
    if current is None or current.provider_turn != turn.provider_turn:
        latest = latest_turn_start(conn)
        if turn.active_at is not None and latest is not None and turn.active_at < latest:
            _close(conn, binding, turn, ProjectedTurnStatus.COMPLETED)
            return
        if current is not None:
            _close(conn, binding, current, ProjectedTurnStatus.COMPLETED)
    record_open_turn(conn, turn)


def observe_projection(conn: Connection, binding: BridgeBinding, item: BridgeProjection) -> None:
    times = [
        parsed.isoformat()
        for value in (item.item.created_at, item.item.started_at, item.item.ended_at)
        if (parsed := parse_utc(value)) is not None
    ]
    _observe(
        conn,
        binding,
        _bridge_turn(
            binding,
            item.provider_turn_id,
            min(times, default=None),
            max(times, default=None),
        ),
    )


def observe_turn_event(conn: Connection, binding: BridgeBinding, event: ArpEvent) -> None:
    failure_detail: str | None = None
    match event:
        case TurnStarted():
            opened = _bridge_turn(binding, event.provider_turn_id or event.turn_id)
            _observe(conn, binding, opened)
            return
        case TurnCompleted():
            if event.interrupted:
                status = ProjectedTurnStatus.INTERRUPTED
            elif event.is_error:
                status = ProjectedTurnStatus.FAILED
                failure_detail = _completed_failure_detail(event)
            else:
                status = ProjectedTurnStatus.COMPLETED
        case TurnFaulted():
            status = ProjectedTurnStatus.FAILED
            failure_detail = event.error
        case _:
            return
    ended, current = _bridge_turn(binding, event.turn_id), read_open_turn(conn)
    if current is not None and current.provider_turn == ended.provider_turn:
        ended = current
    _close(conn, binding, ended, status, failure_detail=failure_detail)


def observe_status(conn: Connection, binding: BridgeBinding, status: AttachedRunStatus) -> None:
    """A session that stopped has no turn in progress."""
    current = read_open_turn(conn)
    if current is None or status == "running":
        return
    _close(
        conn,
        binding,
        current,
        ProjectedTurnStatus.COMPLETED if status == "idle" else ProjectedTurnStatus.INTERRUPTED,
    )
