from datetime import UTC, datetime

from langchain_core.messages import HumanMessage

from base.agents.messages.inbound import ClaimedInbound
from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from base.tests.agent_ids import agent_uuid
from meiva_harness.agent.graph.claim._dispatch import BatchState, dispatch_batch
from meiva_harness.agent.state import AgentState
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.messages.kwargs import read_meiva_kwargs


def _ticking_context(timers: ManualTimers) -> HarnessContext:
    return HarnessContext(
        agent=fixture_slices(default_reader=defaults()),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=lambda: Clock(ClockConfig("UTC", "UTC"), timers=timers, now=timers.now),
    )


# meiva:note
# A system-note row is the one production note whose arrival and pickup differ: it keeps the row's
# creation time as `meiva_created_at` and is picked up at the context clock's instant, not at the
# arrival stamp.
async def test_a_system_note_row_keeps_its_arrival_and_is_picked_up_by_the_contexts_clock() -> None:
    timers = ManualTimers()
    arrival = datetime(2020, 1, 1, tzinfo=UTC)
    batch = BatchState()

    await dispatch_batch(
        _ticking_context(timers),
        AgentState(messages=[HumanMessage(content="hi")]),
        agent_uuid(1),
        [
            ClaimedInbound(
                id=1,
                agent_id=agent_uuid(1),
                content="a peer's note",
                kind="system_note",
                source="system",
                payload={"note_tag": "context"},
                created_at=arrival,
            )
        ],
        batch,
    )

    [note] = batch.new_msgs
    stamps = read_meiva_kwargs(note)
    assert stamps.get("meiva_created_at") == arrival.isoformat()
    assert stamps.get("meiva_picked_up_at") == timers.now().isoformat()
