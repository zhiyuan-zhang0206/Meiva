from __future__ import annotations

# meiva:note
# The compiled graph's shape and Meiva Harness-only contract: every node receives the plugins' state
# channels (a node annotated with the static base class would silently drop them), the topology
# contains only Meiva Harness nodes (no `harness_turn`), and every graph entry rejects external harnesses.
# meiva:link meiva_harness/agent/graph/docs/graph.md
import os
import random
from collections.abc import AsyncIterator, Mapping

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel

import meiva_harness.agent.state as agent_state
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_mapping
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, resolve_meiva_home
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import EMPTY, ExtensionRegistry, FeatureContributions
from meiva.support.context.tests.agents import agent_uuid, fixture_identity
from meiva_harness.agent.graph import build_graph
from meiva_harness.agent.graph._init_context import init_context_node
from meiva_harness.agent.graph.claim.node import claim_node, settle_claimed_batch
from meiva_harness.agent.graph.exec.node import exec_node
from meiva_harness.agent.graph.exec.process import SubprocessExecProcess
from meiva_harness.agent.graph.exec.tests.process_inputs import live_parent_facts
from meiva_harness.agent.graph.hooks.node import hook_node
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel, end_turn_chunk
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.providers.registry import build_model_catalog

_EXTERNAL_HARNESSES = (Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY)


def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


class _Counter(BaseModel):
    seen: int = 0


def test_every_node_receives_the_plugins_state_channels() -> None:
    registry = ExtensionRegistry((("demo", FeatureContributions(state=(_Counter,))),))

    graph = build_graph(None, registry, parent=live_parent_facts(), rng=_rng())

    state_cls = graph.builder.state_schema
    assert state_cls is not agent_state.BaseAgentState
    assert "demo__seen" in state_cls.model_fields
    assert set(graph.builder.nodes) == {"init_context", "claim", "before_turn", "llm", "exec"}
    assert "harness_turn" not in graph.builder.nodes
    for name, spec in graph.builder.nodes.items():
        assert spec.input_schema is state_cls, name
    assert agent_state.AgentState is agent_state.BaseAgentState


def make_context(harness: Harness = Harness.MEIVA) -> MeivaContext:
    return MeivaContext(
        identity=fixture_identity(1),
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        harness=harness,
        llm=ScriptedModel(scripts=[[end_turn_chunk()]]),
        rng=_rng(),
        agent=fixture_slices(default_reader=defaults()),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
    )


async def _stream(
    graph: CompiledStateGraph[AgentState, MeivaContext, AgentState, AgentState],
    state: AgentState,
    context: MeivaContext,
    *,
    agent_id: int = 6984,
) -> AsyncIterator[Mapping[str, object]]:
    async for chunk in graph.astream(  # pyright: ignore[reportUnknownMemberType]
        state,
        {"configurable": {"thread_id": str(agent_id)}},
        context=context,
        stream_mode="updates",
    ):
        yield object_mapping(chunk)


async def test_the_built_in_loop_runs_its_meiva_harness_nodes() -> None:
    graph = build_graph(None, EMPTY, parent=live_parent_facts(), rng=_rng())
    state = AgentState(
        messages=[
            SystemMessage(content="prompt"),
            HumanMessage(
                content="do it",
                additional_kwargs={
                    "meiva_msg_type": "inbound",
                    "meiva_inbound_id": 7,
                    "meiva_source": "system",
                },
            ),
        ],
    )
    seen: list[str] = []
    async for chunk in _stream(graph, state, make_context(Harness.MEIVA)):
        seen.extend(chunk.keys())
        if "llm" in seen:
            break

    assert "before_turn" in seen
    assert "llm" in seen
    assert "harness_turn" not in seen


@pytest.mark.parametrize("harness", _EXTERNAL_HARNESSES)
async def test_compiled_graph_rejects_external_harnesses(harness: Harness) -> None:
    graph = build_graph(None, EMPTY, parent=live_parent_facts(), rng=_rng())
    state = AgentState(messages=[SystemMessage(content="prompt"), HumanMessage(content="hi")])

    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        async for _ in _stream(graph, state, make_context(harness)):
            pass


@pytest.mark.parametrize("harness", _EXTERNAL_HARNESSES)
async def test_every_graph_node_rejects_external_harnesses(harness: Harness) -> None:
    ctx = make_context(harness)
    rt = Runtime(context=ctx)
    cfg: RunnableConfig = {"configurable": {"thread_id": "6984"}}
    state = AgentState(messages=[SystemMessage(content="prompt"), HumanMessage(content="hi")])

    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        _ = await init_context_node(state, rt, cfg)
    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        _ = await claim_node(state, rt, cfg)
    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        _ = await settle_claimed_batch(ctx, state, agent_uuid(6984), [])
    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        _ = await hook_node("before_turn", "llm", [])(state, rt, cfg)
    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        _ = await llm_node(state, rt, cfg, rng=_rng())
    with pytest.raises(RuntimeError, match="Meiva Harness turns"):
        _ = await exec_node(
            state, rt, cfg, process=SubprocessExecProcess(live_parent_facts(), _rng())
        )
