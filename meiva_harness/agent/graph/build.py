# meiva:note
# build_graph: assemble the self-cycling topology, all Command(goto=) routing.
#
# Deps (llm / the Meiva Harness host hooks) are injected via `Runtime[HarnessContext]` —
# build_graph does not take them; the caller passes them via
# `graph.ainvoke(..., context=HarnessContext(...))`. Node functions access them via
# `runtime.context.X`.
#
# The built-in features reach the graph as a value: the caller passes the `ExtensionRegistry` of
# what they declare (`meiva_harness.features.registry.builtin_registry()`, or `EMPTY`). The graph
# is a function of that registry: its hooks run in the hook container nodes, its state classes
# shape the dynamic `AgentState`.
# meiva:link meiva_harness/agent/graph/docs/graph.md


import random

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command

from meiva_harness.agent.graph.hooks.framework import hooks_at
from meiva_harness.agent.graph.hooks.node import hook_node
from meiva_harness.agent.nodes import BEFORE_TURN, CLAIM, END, EXEC, INIT_CONTEXT, LLM, NodeName
from meiva_harness.agent.state import BaseAgentState, build_agent_state
from meiva_harness.context.extensions import ExtensionRegistry
from meiva_harness.context.turn.run import HarnessContext

from ._init_context import init_context_node
from .claim.node import claim_node
from .claim.turn_end import record_stop_evidence, with_meiva_harness_checkpoint
from .exec.node import ExecGoto, exec_node
from .exec.process import ParentFacts, SubprocessExecProcess
from .llm.goto import LlmGoto
from .llm.node import llm_node


def build_graph(
    checkpointer: BaseCheckpointSaver[str] | None,
    extensions: ExtensionRegistry,
    *,
    parent: ParentFacts,
    rng: random.Random,
) -> CompiledStateGraph[BaseAgentState, HarnessContext, BaseAgentState, BaseAgentState]:
    # meiva:note
    # Build the self-cycling Meiva Harness graph — deps injected via ainvoke(context=HarnessContext);
    #     this function takes the checkpointer and the plugin registry, plus what the process
    #     root read for it: the parent facts every exec child is launched from, and the
    #     generator the llm node's retry jitter and the exec envelope identities are drawn from.
    #
    #     5-Node topology:
    #         START → init_context → claim → before_turn → llm ↔ exec → claim
    #
    #     Frontend timeline sync: each node **enter** renders a timeline snapshot
    #     from the in-memory `state.messages` and publishes it via
    #     `node_log.node_lifecycle` before yield (includes msg_count =
    #     `len(state.messages)`); the gateway forwards it to the frontend. Rendering
    #     from in-memory state (not a checkpoint re-read) is race-free: LangGraph
    #     commits checkpoints asynchronously, so a re-read could miss the
    #     just-claimed inbound, but the in-memory state reflects the reducer the
    #     instant it applies. The msg_count protocol lets the frontend distinguish a
    #     single future position (LLM/exec streaming the next message) from a stale
    #     partial via `partial.msg_idx == msg_count`. Fallback (streaming
    #     corruption → non-streaming ainvoke) does not resend streaming events;
    #     after commit, the next node enter's snapshot has the committed version,
    #     and the frontend replaces the partial's dirty tokens with the full content
    #     by item_id.
    #
    #     **Routing entirely via Command(goto=)** — the graph build declares a single static edge
    #     add_edge(START, INIT_CONTEXT); business nodes hardcode default next; the hook
    #     container Node accepts a default_next parameter + decides based on update["goto"] override.
    #
    #     Every node gets `input_schema=state_cls` (the class `build_agent_state` returns): LangGraph would
    #     otherwise narrow a node's state to the class its first parameter is annotated with, and that
    #     annotation is the static base class, which carries none of the plugins' channels.
    #
    #     type: ignore[arg-type] — langgraph add_node stub narrows action to the
    #     single-arg StateNode protocol, but runtime accepts the (state, runtime,
    #     config) multi-arg signature. Functionally correct, just stub doesn't narrow.
    #
    # meiva:link meiva_harness/agent/graph/docs/graph.md

    state_cls = build_agent_state(extensions)
    g = StateGraph(state_cls, context_schema=HarnessContext)
    process = SubprocessExecProcess(parent, rng)

    async def execute(
        state: BaseAgentState, runtime: Runtime[HarnessContext], config: RunnableConfig
    ) -> Command[ExecGoto]:
        command = await exec_node(state, runtime, config, process=process)
        return record_stop_evidence(runtime.context, command)

    async def llm(
        state: BaseAgentState, runtime: Runtime[HarnessContext], config: RunnableConfig
    ) -> Command[LlmGoto]:
        command = await llm_node(state, runtime, config, rng=rng)
        return record_stop_evidence(runtime.context, command)

    async def init_context(
        state: BaseAgentState, runtime: Runtime[HarnessContext], config: RunnableConfig
    ) -> Command[NodeName]:
        command = await init_context_node(state, runtime, config)
        return (
            with_meiva_harness_checkpoint(runtime.context, command)
            if command.goto == END
            else command
        )

    g.add_node(  # type: ignore[arg-type]
        INIT_CONTEXT,
        init_context,  # pyright: ignore[reportArgumentType]
        input_schema=state_cls,
        destinations=(CLAIM, BEFORE_TURN),
    )
    g.add_node(CLAIM, claim_node, input_schema=state_cls)  # type: ignore[arg-type]
    g.add_node(  # type: ignore[arg-type]
        BEFORE_TURN,
        hook_node(  # pyright: ignore[reportArgumentType]
            "before_turn", default_next=LLM, hooks=hooks_at("before_turn", extensions)
        ),
        input_schema=state_cls,
        destinations=(LLM, CLAIM),
    )
    g.add_node(LLM, llm, input_schema=state_cls)  # type: ignore[arg-type]
    g.add_node(EXEC, execute, input_schema=state_cls)  # type: ignore[arg-type]
    g.add_edge(START, INIT_CONTEXT)
    if checkpointer is None:
        checkpointer = MemorySaver()
    return g.compile(checkpointer=checkpointer)  # pyright: ignore[reportUnknownMemberType]
