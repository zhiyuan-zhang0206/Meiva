"""`init_context` node — the sole owner of the agent's standing message head.

The head is the SystemMessage plus the ordered context notes. It used to be
assembled in four hand-copied places (claim's cold start, claim's stale-pop,
claim's compact return, the auto-compact hook); the drift between those copies
is what these tests pin down now that there is one owner.
"""

import os
import random
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.runtime import Runtime

from base.api_contracts.harness.model.operations import ModelFacts
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_mapping, object_of
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.log.tests.log_records import loguru_records as loguru_records
from base.packages.skills.indexing.tests.homes import start_without_builtins
from base.paths import skills_dir
from meiva.sdk_surface.context.process.tests.context_home import (
    context_over_unit_home as context_over_unit_home,
)
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import (
    EMPTY,
    ExtensionRegistry,
    FeatureContributions,
    PromptSection,
)
from meiva.support.context.tests.agents import fixture_identity, fixture_workspace
from meiva.support.turn_resources import HostedTurnResources
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva.tests.fixtures.pin_agent import snapshot_clients
from meiva_harness.agent.graph._init_context import init_context_node
from meiva_harness.agent.graph.hooks.tests.scripted_model import closing_chunk
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_host import as_meiva_harness_host
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel
from meiva_harness.agent.graph.tests.node_output import messages_of
from meiva_harness.agent.state import AgentState, CapabilitiesState, ContextReset
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


_TID = 7


def _config(tid: int) -> RunnableConfig:
    return {"configurable": {"thread_id": str(tid)}}


def _runtime(
    home: Path,
    hosted: bool,
    extensions: ExtensionRegistry = EMPTY,
    *,
    resources: HostedTurnResources | None = None,
    harness: Harness = Harness.MEIVA,
    agent_id: int | None = None,
    pins: Mapping[str, object] | None = None,
    llm: BaseChatModel | None = None,
    catalog: ModelCatalog | None = None,
) -> Runtime[MeivaContext]:
    """Without a Meiva Harness host the node takes the container path."""
    _ = start_without_builtins(home)
    ctx = MeivaContext(
        meiva_home=home,
        environ=os.environ,
        user_home=Path.home(),
        identity=fixture_identity(_TID if agent_id is None else agent_id, home=home),
        clients=snapshot_clients(),
        harness=harness,
        hosted_resources=resources,
        llm=llm if llm is not None else AsyncMock(),
        agent=fixture_slices(pins, default_reader=defaults(agent__history_dump_enabled=False)),
        extensions=extensions,
        catalog=catalog or build_model_catalog(home=home),
        clock_factory=system_clock,
    )
    if not hosted:
        return Runtime(context=ctx)
    workspace = fixture_workspace(_TID, home)
    workspace.mkdir(parents=True, exist_ok=True)
    return Runtime(context=as_meiva_harness_host(ctx, workspace))


# meiva:note
# The notes a window of this agent opens with: the sandbox timeout, then the one about an expand
# entry that names nothing.
_HEAD = ("exec_timeout", "sdk_expand")
_BROKEN_EXPAND = {"sdk_expand_in_system_prompt": ["shell", "context"]}


def _install_skill(home: Path, name: str, description: str) -> None:
    root = skills_dir(home) / name
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nBODY\n", encoding="utf-8"
    )


def _tags(msgs: list[AnyMessage]) -> list[str | None]:
    return [m.additional_kwargs.get("meiva_note_tag") for m in msgs]


@pytest.fixture
def named_machine(set_machine_identity: Callable[..., None]) -> None:
    """A machine with a name: the capability index the node renders needs one."""
    set_machine_identity(name="test-machine")


async def test_empty_window_lays_down_system_prompt_then_notes(unit_home: Path) -> None:
    """An empty window is the one condition that triggers establishment: the
    SystemMessage first, then the notes in their fixed order."""
    cmd = await init_context_node(
        AgentState(), _runtime(unit_home, True, pins=_BROKEN_EXPAND), _config(_TID)
    )

    msgs = messages_of(cmd)
    assert isinstance(msgs[0], SystemMessage)
    assert str(msgs[0].content) != ""
    assert _tags(msgs) == [None, *_HEAD]
    assert cmd.goto == "claim"


async def test_a_plugin_section_reaches_the_head_through_the_context_registry(
    unit_home: Path,
) -> None:
    """A plugin's declared section is laid down because the turn's context carries its
    registry — and is absent from a context that carries none."""

    def plugin_section(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
        return "## Declared by a plugin"

    contributions = FeatureContributions(system_prompt_sections=(PromptSection(plugin_section),))
    registry = ExtensionRegistry((("demo", contributions),))

    with_plugin = await init_context_node(
        AgentState(), _runtime(unit_home, True, registry), _config(_TID)
    )
    without = await init_context_node(AgentState(), _runtime(unit_home, True), _config(_TID))

    assert "## Declared by a plugin" in messages_of(with_plugin)[0].text
    assert "## Declared by a plugin" not in messages_of(without)[0].text


async def test_intact_window_is_a_pass_through(unit_home: Path) -> None:
    """A live conversation is left alone — no head, no re-injection, no update."""
    tid = _TID
    state = AgentState(
        messages=[SystemMessage(content="sys"), HumanMessage(content="prev")],
        cwd=str(Path.home()),
    )

    cmd = await init_context_node(state, _runtime(unit_home, True), _config(tid))

    assert cmd.update is None
    assert cmd.goto == "claim"


async def test_parked_tail_lands_behind_the_head(unit_home: Path) -> None:
    """What a compaction parks — the summary, then any chats co-batched with it —
    is laid down after the notes, and the requester's resume is honoured."""
    tid = _TID
    summary = HumanMessage(content="THE-SUMMARY")
    chat = HumanMessage(content="a chat that arrived with the compact")
    state = AgentState(
        context_reset=ContextReset(tail=[summary, chat], resume="before_turn"),
    )

    cmd = await init_context_node(
        state,
        _runtime(unit_home, True, pins=_BROKEN_EXPAND),
        _config(tid),
    )

    assert cmd.update is not None

    msgs = cast("list[AnyMessage]", cmd.update["messages"])
    assert isinstance(msgs[0], SystemMessage)
    assert _tags(msgs[1:3]) == list(_HEAD)
    assert msgs[3] is summary
    assert msgs[4] is chat
    assert cmd.goto == "before_turn"


async def test_consumed_reset_is_cleared(unit_home: Path) -> None:
    """The channel is written back to its default, so a later invocation cannot
    replay the same tail into a second window."""
    tid = _TID
    state = AgentState(
        context_reset=ContextReset(tail=[HumanMessage(content="s")], resume="llm"),
    )

    cmd = await init_context_node(state, _runtime(unit_home, True), _config(tid))

    reset = cmd.update["context_reset"]  # type: ignore[index]
    assert reset.tail == []  # pyright: ignore[reportUnknownMemberType]
    assert reset.resume == "claim"  # pyright: ignore[reportUnknownMemberType]


async def test_head_is_identical_whether_or_not_the_window_had_history(unit_home: Path) -> None:
    """The regression this node exists to prevent.

    Establishment used to run in four hand-maintained copies of the same ordered
    list, and they had drifted: the preloaded-skills note was appended at cold
    start, never popped by the stale-pop block, and missing from claim's
    post-compact list — so an agent-authored compaction silently dropped it while
    an auto-compaction kept it. With one owner and one condition (an empty
    window), every path that empties the window gets the same head.
    """
    runtime = _runtime(unit_home, True, pins=_BROKEN_EXPAND)

    cold = await init_context_node(AgentState(), runtime, _config(_TID))
    # A compaction reaches this node the same way: the window is already empty
    # (RemoveMessage(REMOVE_ALL) applied), with the summary parked.
    post_compact = await init_context_node(
        AgentState(context_reset=ContextReset(tail=[HumanMessage(content="sum")], resume="llm")),
        runtime,
        _config(_TID),
    )

    assert _tags(messages_of(cold)) == [None, *_HEAD]
    # meiva:note
    # Same head, then the summary.
    assert _tags(messages_of(post_compact)) == [None, *_HEAD, None]


@pytest.mark.usefixtures("named_machine")
async def test_a_compaction_in_the_same_pass_keeps_its_summary_and_its_head(
    unit_home: Path, hosted_resources: HostedTurnResources
) -> None:
    """A simultaneous skill install survives the hook-to-LLM compaction path.

    Drive the real hooks, LLM node, reducer, and context rebuilder: reminders
    defer, the LLM operation clears the old window, and the new standing head
    contains the newly installed skill along with the committed summary.
    """
    from langgraph.graph.message import add_messages

    from meiva_harness.agent.graph.hooks.framework import framework_hooks
    from meiva_harness.agent.hooks import make_hook_runner

    _install_skill(unit_home, "alpha", "Alpha desc")
    tid = _TID
    pins = {"skills_to_inject_into_system_prompt": ["*"]}
    catalog = with_compact_tuning(build_model_catalog(home=unit_home), hard=1e-6, soft=1e-6)

    established = await init_context_node(
        AgentState(),
        _runtime(
            unit_home,
            True,
            resources=hosted_resources,
            pins=pins,
            catalog=catalog,
        ),
        _config(tid),
    )

    # A skill lands mid-window, and the window is simultaneously over the
    # force-compact ceiling — one turn, both triggers.
    _install_skill(unit_home, "beta", "Beta desc")
    summary_text = "compacted summary " * 100
    fake_llm = ScriptedModel(scripts=[[closing_chunk(AIMessage(content=summary_text))]])

    state = AgentState(
        messages=[
            *established.update["messages"],  # type: ignore[index]
            HumanMessage(content="x" * 4000, id="h0"),
        ],
        capabilities=established.update["capabilities"],  # type: ignore[index]
    )
    cmd = await make_hook_runner(
        "before_turn", "llm", [(None, hook) for hook in framework_hooks()["before_turn"]]
    )(
        state,
        _runtime(
            unit_home,
            True,
            resources=hosted_resources,
            pins=pins,
            catalog=catalog,
            llm=fake_llm,
        ),
        _config(tid),
    )

    assert cmd.goto == "llm"
    hook_update = cast("dict[str, object]", cmd.update)
    assert (
        isinstance(hook_update, dict) and "messages" not in hook_update
    )  # Both hooks defer to the model operation.
    from meiva_harness.agent.graph.llm.node import llm_node

    cmd = await llm_node(
        state,
        _runtime(
            unit_home,
            True,
            resources=hosted_resources,
            pins=pins,
            catalog=catalog,
            llm=fake_llm,
        ),
        _config(tid),
        rng=_rng(),
    )
    assert cmd.goto == "init_context"
    assert isinstance(cmd.update, dict)
    # The reducer that makes the bug possible. With the note deferred there is
    # nothing to append behind the wipe, so the window really is empty — which is
    # the only state this node treats as "establish me".
    committed = cast(
        "list[AnyMessage]",
        add_messages(list(state.messages), cmd.update["messages"]),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    )
    assert committed == []

    reestablished = await init_context_node(
        AgentState(messages=committed, context_reset=cmd.update["context_reset"]),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
        _runtime(
            unit_home,
            True,
            resources=hosted_resources,
            pins=pins,
            catalog=catalog,
        ),
        _config(tid),
    )

    assert reestablished.update is not None

    msgs = cast("list[AnyMessage]", reestablished.update["messages"])
    assert isinstance(msgs[0], SystemMessage)
    # The rebuilt index carries the skill the deferred note would have named —
    # which is why deferring costs nothing.
    assert "- `meiva.skills.beta` — Beta desc" in str(msgs[0].content)
    # And the compaction's summary made it into the new window.
    assert summary_text in str(msgs[-1].content)


# ── checkpoint round-trip ──
# `context_reset` is the first state channel to carry messages, so the parked
# tail crosses the checkpointer between the node that parks it and the node that
# consumes it. A compaction that survived the write but lost its summary on the
# read would drop the agent's whole memory of the window it just compacted.


def test_parked_tail_survives_the_checkpoint_round_trip() -> None:
    from langchain_core.messages import HumanMessage

    serde = JsonPlusSerializer()
    parked = ContextReset(
        tail=[
            HumanMessage(
                content="the summary", additional_kwargs={"meiva_msg_type": "compact_summary"}
            ),
            HumanMessage(content="a chat co-batched with the compact"),
        ],
        resume="before_turn",
    )

    restored = object_of(serde.loads_typed, serde.dumps_typed(parked))

    assert isinstance(restored, ContextReset)
    assert [m.content for m in restored.tail] == [
        "the summary",
        "a chat co-batched with the compact",
    ]
    # The kwargs are what the timeline classifies the summary by — a bare
    # HumanMessage would render as a user turn.
    assert object_mapping(restored.tail[0].additional_kwargs)["meiva_msg_type"] == "compact_summary"
    assert restored.resume == "before_turn"


# `capabilities.indexed` crosses the checkpointer too — it is written by this
# node and read a turn later by the drift check. A snapshot that came back empty
# would make the whole installed catalog look newly installed; one that came back
# as `None` would silently disarm the check for the rest of the window.


def _round_trip(serde: JsonPlusSerializer, state: CapabilitiesState) -> CapabilitiesState:
    restored = object_of(serde.loads_typed, serde.dumps_typed(state))
    assert isinstance(restored, CapabilitiesState)
    return restored


def test_capabilities_snapshot_survives_the_checkpoint_round_trip() -> None:

    serde = JsonPlusSerializer()

    recorded = CapabilitiesState(indexed={"alpha", "web-ai:deep-research"})
    restored = _round_trip(serde, recorded)
    assert restored.indexed == {"alpha", "web-ai:deep-research"}

    # "never recorded" has to stay distinguishable from "recorded as empty":
    # they take opposite branches in the drift check.
    assert _round_trip(serde, CapabilitiesState()).indexed is None
    assert _round_trip(serde, CapabilitiesState(indexed=set())).indexed == set()
