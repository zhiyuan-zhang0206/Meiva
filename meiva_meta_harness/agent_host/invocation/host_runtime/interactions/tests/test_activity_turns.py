"""Turn counts in the activity chart come from the turn record, open turn included."""

from datetime import UTC, datetime
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity_turns import (
    TurnActivity,
    accumulate_turn_activity,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    record_open_turn,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB


def test_the_turn_in_progress_counts_as_started(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    AGENT_DB.ensure(database, darwin=False, timeout_s=0)
    at = "2026-12-21T10:00:00+00:00"
    buckets: dict[datetime, TurnActivity] = {}
    with AGENT_DB.write(database, darwin=False, timeout_s=0) as conn:
        record_open_turn(conn, OpenTurn("claude_code", "session-1", "p1", at, at))
        accumulate_turn_activity(
            conn,
            AGENT,
            datetime(2026, 12, 21, tzinfo=UTC),
            datetime(2026, 12, 22, tzinfo=UTC),
            buckets,
        )
    (bucket,) = buckets.values()
    assert (bucket.started, bucket.completed) == (1, 0)
