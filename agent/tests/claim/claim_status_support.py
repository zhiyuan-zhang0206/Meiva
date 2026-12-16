"""Claim-node test support shared by the topic files: the compact-tail reader and the compact-cycle pairing over published live events."""

import json

from langchain_core.messages import AnyMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from agent.state import ContextReset
from base.agents.tests.langgraph_views import command_update
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.events.live.tests.live_capture import LiveEvents
from base.host.boundary.fields import str_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

__all__ = [
    "compact_tail",
    "pair_compact_cycles",
]


# meiva:note
# The published live events as JSON objects whose values are `object`, so a reader narrows each
# field it asserts on instead of holding the `Any` that `json.loads` returns.
async def _published(live: LiveEvents) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for payload in await live.payloads():
        event = object_of(json.loads, payload)
        assert is_object_dict(event)
        events.append(event)
    return events


def compact_tail[Node](cmd: Command[Node]) -> list[AnyMessage]:
    """Assert the transport a compaction now uses — the window is cleared and
    rebuilding the standing head is handed to `init_context` — and return the
    parked tail, which is what this claim batch decided belongs behind it."""
    from langchain_core.messages.modifier import RemoveMessage as _Rm

    update = command_update(cmd)
    msgs = update["messages"]
    assert is_object_list(msgs)
    assert len(msgs) == 1, f"expected the sentinel alone, got {len(msgs)} messages"
    assert isinstance(msgs[0], _Rm)
    assert msgs[0].id == REMOVE_ALL_MESSAGES  # pyright: ignore[reportUnknownMemberType]
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    return reset.tail


# meiva:note
# Every published event for `role`, in publish order.
def _events_with_role(events: list[dict[str, object]], role: str) -> list[dict[str, object]]:
    return [event for event in events if event.get("role") == role]


async def pair_compact_cycles(
    live: LiveEvents,
) -> list[tuple[dict[str, object], dict[str, object]]]:
    """Pair every compact_started with its exactly-one compact_finished.

    an earlier Task's completeness invariant: a started run reaches exactly one
    terminal state (success / failure / replaced), otherwise the frontend's
    ticking block would hang forever. Returns (started, finished) pairs in
    start order.
    """
    events = await _published(live)
    started = _events_with_role(events, "compact_started")
    finished = _events_with_role(events, "compact_finished")
    by_id = {str_field(e, "compact_id"): e for e in finished}
    assert len(finished) == len(by_id), f"duplicate terminal for one run: {finished}"
    assert {str_field(e, "compact_id") for e in started} == set(by_id), (
        f"unpaired compact runs: started={started}, finished={finished}"
    )
    return [(s, by_id[str_field(s, "compact_id")]) for s in started]
