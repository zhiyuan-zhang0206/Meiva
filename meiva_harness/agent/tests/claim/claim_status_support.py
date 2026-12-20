"""Claim-node test support shared by the topic files: the compact-tail reader."""

from langchain_core.messages import AnyMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.host.boundary.json_values import is_object_list
from base.tests.langgraph_views import command_update
from meiva_harness.agent.state import ContextReset

__all__ = [
    "compact_tail",
]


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
