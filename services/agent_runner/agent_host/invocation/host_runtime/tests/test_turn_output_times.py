"""A turn's first and last output times come from the writes that project its output."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base.agents.history.timeline_item import TimelineItem
from base.cluster.authority.peer_contract.tests.signing import AGENT
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_store import write_work_step
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)

from .host_fixture import fixed_reply, fixture_host, submit_chat

_CLAIM = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


class _Clock:
    def __init__(self) -> None:
        self.value = _CLAIM

    def now(self) -> datetime:
        return self.value


def _times(conn: sqlite3.Connection, inbox_id: int) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT started_at, first_output_at, last_output_at, ended_at FROM host_turn_timing "
        "WHERE inbox_id = ?",
        (inbox_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


async def test_work_steps_and_the_reply_set_first_and_last_output(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    clock = _Clock()
    step = TimelineItem(item_id="tool", kind="agent_code", payload="ls")

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        inbox_id = turn.inbound.receipt.inbox_id
        for offset, item in (
            (5, step),
            (6, step),  # unchanged: not output
            (9, step.model_copy(update={"payload": "ls -la"})),
        ):
            with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
                _ = write_work_step(
                    conn, turn.generation, inbox_id, item, now=_CLAIM + timedelta(seconds=offset)
                )
        clock.value = _CLAIM + timedelta(seconds=12)
        return fixed_reply("done")

    inbox = submit_chat(writes, "Start")
    turns = HostTurnExecutor(writes, execute, clock.now)
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert _times(conn, inbox) == (
            _CLAIM.isoformat(),
            (_CLAIM + timedelta(seconds=5)).isoformat(),
            (_CLAIM + timedelta(seconds=12)).isoformat(),
            (_CLAIM + timedelta(seconds=12)).isoformat(),
        )


async def test_a_turn_without_output_keeps_no_output_time(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    clock = _Clock()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        clock.value = _CLAIM + timedelta(seconds=3)
        return fixed_reply("silent").model_copy(update={"reply_ref": None})

    inbox = submit_chat(writes, "Quiet")
    turns = HostTurnExecutor(writes, execute, clock.now)
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert _times(conn, inbox) == (
            _CLAIM.isoformat(),
            None,
            None,
            (_CLAIM + timedelta(seconds=3)).isoformat(),
        )
