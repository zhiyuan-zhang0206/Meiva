"""The claim node's container mode: with no Native inbox it dispatches nothing."""

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END
from langgraph.types import Command

from agent.graph import claim_node
from agent.graph.claim.tests.claim_support import make_runtime, thread_config
from agent.state import AgentState
from base.db.code_version_gate import ProcessDbGate


async def test_container_mode_continues_without_touching_messages(*, database_gate: ProcessDbGate):
    """No Native inbox → container mode skips all inbound dispatch and heads to
    before_llm without writing messages. The system prompt an eval starts from is
    laid down by `init_context`, which runs before claim (see
    agent/graph/tests/test_init_context.py)."""
    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="<sys>")]),
        make_runtime(database_gate=database_gate),
        thread_config(1),
    )
    assert isinstance(cmd, Command)
    assert cmd.goto == "before_turn"
    assert cmd.update == {"halted": False}


async def test_container_mode_halted_routes_to_end(*, database_gate: ProcessDbGate):
    """No Native inbox + state.halted=True → goto END (after eval finishes one round exec exit 42/43 →
    halted=True means this ainvoke should end, no dispatch, no inject)."""
    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True),
        make_runtime(database_gate=database_gate),
        thread_config(1),
    )
    assert isinstance(cmd, Command)
    assert cmd.goto == END
    # should not have update.messages (END route writes no message)
    assert cmd.update is None or "messages" not in (cmd.update or {})  # type: ignore[operator]


async def test_container_mode_continue_clears_halted(*, database_gate: ProcessDbGate):
    """No Native inbox + state.messages non-empty + halted=False → goto before_llm,
    update={'halted': False} (clear halted state to enter next LLM round)."""
    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys"), HumanMessage(content="hi")]),
        make_runtime(database_gate=database_gate),
        thread_config(1),
    )
    assert isinstance(cmd, Command)
    assert cmd.goto == "before_turn"
    assert cmd.update["halted"] is False  # type: ignore[index]
