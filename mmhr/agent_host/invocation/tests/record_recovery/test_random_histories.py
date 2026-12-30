"""Turns that queue, stream and are read late in any mix end in the order in which they ran, and to
show them again changes nothing.

Each session counts its turns anew, and a turn can begin in the moment in which the last one ended.
One known case is left out, as the decision on the timeline says: a turn is projected before the next
one has ended.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from random import Random
from sqlite3 import Connection

import pytest

from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemStatus
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProviderTurn,
    TurnObservation,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    show_turn,
    write_projection,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from mmhr.agent_host.invocation.settlement.open_turn import OpenTurn
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    unpublished_turns,
)
from mmhr.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
    QueuedLane,
    from_user,
    record_host,
    record_time,
    seed_legacy_pickup,
    seed_legacy_step,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4

_ENDED = record_time() + timedelta(hours=1)
# Which of its start and its end a record tells.
_KNOWN_TIMES = ((True, True), (True, False), (False, True))


@dataclass
class _Turn:
    number: int
    session: str
    name: str
    ended: int
    steps: tuple[str, ...]
    takes_input: bool
    replies: bool
    known_times: tuple[bool, bool]
    inbox_id: int | None = None
    key: str | None = None

    @property
    def shown(self) -> list[str]:
        return [*([f"input {self.number}"] if self.takes_input else []), *self.steps]

    def at(self, minute: int) -> str:
        return (record_time() + timedelta(minutes=10 * self.number + minute)).isoformat()

    def evidence(self) -> TurnEvidencePlan:
        steps = tuple(
            TimelineItem(item_id=step, kind="assistant_message", payload=step)
            for step in self.steps
        )
        return TurnEvidencePlan(
            steps,
            has_reply=self.replies,
            reply_mode="naive",
            reply_text=self.steps[-1] if self.replies else None,
        )

    def observation(self) -> TurnObservation:
        starts, ends = self.known_times
        return TurnObservation(
            ProjectedTurnResult(
                harness="antigravity", session_id=self.session, provider_turn_id=self.name
            ),
            ProjectedTurnStatus.COMPLETED,
            origin="harness" if self.key is None else "input",
            input_keys=() if self.key is None else (self.key,),
            started_at=self.at(0) if starts else None,
            ended_at=self.at(self.ended) if ends else None,
        )


def _turns(random: Random) -> list[_Turn]:
    session, place, turns = 0, 0, list[_Turn]()
    for number in range(random.randint(2, 5)):
        if random.random() < 0.3:
            session, place = session + 1, 0
        turns.append(
            _Turn(
                number,
                f"session-{session}",
                f"turn-{place}",
                random.choice((5, 10)),
                tuple(f"step {number}.{step}" for step in range(random.randint(1, 3))),
                takes_input=random.random() < 0.7,
                replies=random.random() < 0.7,
                known_times=random.choice(_KNOWN_TIMES),
            )
        )
        place += 1
    return turns


def _open_rows(conn: Connection) -> dict[str, tuple[str, str]]:
    rows = TimelineStoreV4().read_page(conn, limit=100).items
    return {
        row.item_id: (row.seq, row.rev)
        for row in rows
        if row.status is TimelineItemStatus.STREAMING
    }


@dataclass
class _History:
    writes: HostLocalWrites
    random: Random
    unread: list[_Turn] = field(default_factory=list)

    @property
    def lane(self) -> LaneRecords:
        return LaneRecords(self.writes, record_time)

    def queue(self, turn: _Turn) -> None:
        if not turn.takes_input or turn.inbox_id is not None:
            return
        turn.inbox_id = self.writes.accept(from_user(f"input {turn.number}")).receipt.inbox_id
        turn.key = combined_input_key(AGENT, [turn.inbox_id])
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            record_delivery_batch(
                conn, turn.key, [turn.inbox_id], agent=AGENT, created_at=turn.at(0)
            )

    def read_records(self, chance: float = 0.15) -> None:
        """Project some of the turns that ended. That moves no row that is still open."""
        for turn in [turn for turn in self.unread if self.random.random() < chance]:
            self.unread.remove(turn)
            with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
                watched = _open_rows(conn)
                _ = write_projection(conn, turn.observation(), turn.evidence(), now=_ENDED)
                assert _open_rows(conn) == watched

    async def run(self, turn: _Turn) -> None:
        self.queue(turn)
        inputs = () if turn.inbox_id is None else (turn.inbox_id,)
        opened = OpenTurn("antigravity", turn.session, turn.name, turn.at(0), turn.at(0), inputs)
        await self.lane.open_turn(AGENT, opened)
        self.read_records()
        seed_legacy_pickup(self.writes, inputs)
        for step in turn.steps:
            self.read_records()
            if self.random.random() < 0.5:
                await self.show_live(turn, step)
        self.read_records(1)
        await self.lane.end_turn(AGENT, opened.provider_turn)
        self.unread.append(turn)

    async def show_live(self, turn: _Turn, step: str) -> None:
        names = ProviderTurn(turn.session, turn.name)
        _ = seed_legacy_step(
            self.writes,
            TimelineItem(item_id=step, kind="assistant_message", payload="", activity_pending=True),
            turn_id="live",
            provider_turn=names,
            harness=Harness.ANTIGRAVITY,
        )
        self.read_records(0.5)
        item = TimelineItem(item_id=step, kind="assistant_message", payload=step)
        _ = seed_legacy_step(
            self.writes, item, turn_id="live", provider_turn=names, harness=Harness.ANTIGRAVITY
        )

    def catch_up(self, turns: list[_Turn]) -> list[str]:
        """Show what is missing, as between two turns; what the timeline then says."""
        evidence = {(turn.session, turn.name): turn.evidence() for turn in turns}
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            for turn in unpublished_turns(conn):
                name = (turn.result.session_id, turn.result.provider_turn_id)
                _ = show_turn(conn, turn, evidence[name], now=_ENDED)
            assert not unpublished_turns(conn)
            rows = TimelineStoreV4().read_page(conn, limit=100).items
            for turn in turns:
                projected = read_projected_turn(conn, turn.observation().turn_key)
                assert projected is not None
                assert show_turn(conn, projected, turn.evidence(), now=_ENDED) == projected
            assert TimelineStoreV4().read_page(conn, limit=100).items == rows
        return [row.payload for row in rows if row.source != "now_shown"]


@pytest.mark.parametrize("seed", range(40))
async def test_turns_end_in_the_order_in_which_they_ran(tmp_path: Path, seed: int) -> None:
    random = Random(seed)  # noqa: S311 -- a seeded history, not a secret
    history = _History(record_host(tmp_path.resolve(), QueuedLane()), random)
    turns = _turns(random)
    for turn in turns:
        for later in turns[turn.number + 1 :]:
            if random.random() < 0.5:
                history.queue(later)
        await history.run(turn)
    history.read_records(1)
    assert history.catch_up(turns) == [row for turn in turns for row in turn.shown]
