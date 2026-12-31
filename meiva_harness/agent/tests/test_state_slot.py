"""`meiva.state` / `meiva.state_update` / `meiva.state.<plugin>` namespace view behavior guard.

Plugin <-> framework IPC channel — `meiva_harness/agent/graph/exec/node.py:exec_node_impl` runs the
exec in one disposable subprocess: the child rebuilds `meiva.state` from the
request-envelope snapshot. Inside the exec the plugin reads
meiva.state and writes meiva.state_update through the SDK; at the end of the turn
meiva.state_update is merged into Command(update=...).
Commit entry validates keys — must be prefixed fields declared in a plugin's `state` contribution,
not base field names, not unregistered typos.

Reading meiva.state goes through namespace view: `meiva.state.<plugin_name>.<field>` auto
de-prefix (`build_agent_state.__getattr__`); writing meiva.state_update still uses prefixed
keys (`"<plugin>__<field>"`) because state_update is the LangGraph reducer input.
"""

import random
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    MessageLikeRepresentation,
    RemoveMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field

import meiva
from base.clock.tests.fakes import system_clock
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.host.boundary.json_values import is_object_list
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, resolve_meiva_home
from base.tests.agent_identity import fixture_identity
from base.tests.langgraph_views import command_update
from meiva.sdk_surface.context.process import process_context
from meiva.tests.fixtures.exec_slot import unbind_exec_turn
from meiva_harness.agent.graph.exec.node import exec_node_impl
from meiva_harness.agent.graph.exec.process import SubprocessExecProcess
from meiva_harness.agent.graph.exec.tests.process_inputs import live_parent_facts
from meiva_harness.agent.state import BaseAgentState, PluginStateHandle, build_agent_state
from meiva_harness.agent.tests.state_slot_views import (
    GraphInput,
    graph_builder,
    nonexistent_namespace,
    state_update,
)
from meiva_harness.context.extensions import ExtensionRegistry, FeatureContributions
from meiva_harness.context.turn.resources import HostedTurnResources
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.messages.guard import MessagesMutationError


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


@pytest.fixture(autouse=True)
def reset_state_slot():
    """Before/after each test, force reset slots back to None — do not restore previous (would mask test
    leaks). Module-level slots should default to None; any leftover value is a bug."""
    unbind_exec_turn()
    yield
    unbind_exec_turn()


def _registry(**plugins: type[BaseModel]) -> ExtensionRegistry:
    """A registry where each keyword plugin declares the one given state class."""
    return ExtensionRegistry(
        tuple((name, FeatureContributions(state=(cls,))) for name, cls in plugins.items())
    )


# ── Unit: reducer-delta accumulation (cc-backend-runtime P1) ──


def _set_union(current: set[str], new: set[str]) -> set[str]:
    return current | new


def test_handle_update_accumulates_reducer_deltas_within_turn():
    """Two update() calls to the SAME reducer field in one turn must both reach
    the committed delta: read() inside the turn saw both, and the turn-end
    commit must too. The pre-fix raw-overwrite committed only the last delta
    ({"b"}), silently dropping {"a"} from the checkpoint — the docstring's own
    example pattern (seen: Annotated[set, _set_union])."""

    class _PluginState(BaseModel):
        seen: Annotated[set[str], _set_union] = Field(default_factory=set)

    handle = PluginStateHandle(_PluginState, "delta_test")

    state = MagicMock()
    # Model the working copy the exec node installed: channel key
    # "delta_test__seen" starts as the checkpoint value.
    state.delta_test__seen = set()
    process_context.set_state(state)
    process_context.set_state_update({})

    handle.update({"seen": {"a"}})
    handle.update({"seen": {"b"}})

    assert handle.read().seen == {"a", "b"}  # working copy sees both
    assert meiva.state_update["delta_test__seen"] == {"a", "b"}, (
        "committed delta must carry every update of the turn, not just the last"
    )


def test_handle_update_rejects_targeted_removal_of_checkpoint_message():
    """The append-only invariant: a
    plugin may append, wipe (REMOVE_ALL), or modify the last message — it may
    NOT delete an older message. The working-copy merge runs the guarded
    reducer, so the violation fails inside the exec turn (before any commit).

    (This test used to pin the raw accumulation semantics for a targeted
    RemoveMessage; that shape is now illegal, and the accumulation
    machinery is now covered by the REMOVE_ALL test below and the appends
    test after it.)"""

    m1 = HumanMessage(content="a", id="m1")
    m2 = HumanMessage(content="b", id="m2")

    class _PluginState(BaseModel):
        messages: Annotated[list[AnyMessage], add_messages] = Field(default_factory=list)

    handle = PluginStateHandle(_PluginState, "delta_test")

    state = MagicMock()
    # Checkpoint value the exec node installed into the working copy.
    state.messages = [m1, m2]
    process_context.set_state(state)
    process_context.set_state_update({})

    # Appending is fine...
    handle.update({"messages": [HumanMessage(content="c", id="m3")]})
    assert handle.read().messages[-1].id == "m3"
    # ...but removing an older checkpoint message must fail fast.
    with pytest.raises(MessagesMutationError):
        handle.update({"messages": [RemoveMessage(id="m1")]})


def test_handle_update_remove_all_marker_survives_accumulation():
    """REMOVE_ALL must not be absorbed by the accumulation: applied to the
    accumulated delta it wipes the delta itself — the commit then sees 'no
    update' and the checkpoint keeps its messages while read() saw an empty
    list (silent divergence). Concatenation keeps the marker, and the commit
    removes everything."""

    m1 = HumanMessage(content="a", id="m1")
    m2 = HumanMessage(content="b", id="m2")
    m3 = HumanMessage(content="c", id="m3")

    class _PluginState(BaseModel):
        messages: Annotated[list[AnyMessage], add_messages] = Field(default_factory=list)

    handle = PluginStateHandle(_PluginState, "delta_test")

    state = MagicMock()
    state.messages = [m1, m2]
    process_context.set_state(state)
    process_context.set_state_update({})

    handle.update({"messages": [m3]})
    handle.update({"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES)]})

    acc = state_update()["messages"]
    expected: list[MessageLikeRepresentation] = [m3, RemoveMessage(id=REMOVE_ALL_MESSAGES)]
    assert acc == expected, "REMOVE_ALL must ride along in the accumulated delta"
    assert handle.read().messages == []
    assert add_messages([m1, m2], expected) == []


# ── Core-key whitelist: only `messages` is plugin-writable ─────


def test_plugin_state_schema_rejects_non_messages_core_key() -> None:
    """Declaring any BaseAgentState core key other than `messages` is rejected
    when the schema is built, with a clear error — those fields are framework-managed
    every turn. Pre-fix this silently registered and let the plugin write
    (and clobber) the core channel."""

    class _Halting(BaseModel):
        halted: bool = False

    with pytest.raises(ValueError, match="core state field 'halted'"):
        build_agent_state(_registry(delta_test=_Halting))


async def test_exec_node_merges_plugin_messages_with_framework_toolmessage(tmp_path: Path):
    """A plugin that declared `messages` and wrote it this turn must not lose
    the exec ToolMessage: merge_exec_notes combines both deltas into the
    Command — the exec result FIRST, plugin notes after (Anthropic-compat
    wire contract: tool_use must be immediately followed by tool_result, a
    note in between 400s; see exec/_notes.py) — so the checkpoint keeps both.
    Pre-fix the dict **spread let the plugin's delta replace the framework's,
    silently dropping the ToolMessage."""

    # The plugin declares the base `messages` field — the whitelisted core key —
    # so its messages delta passes _validate_plugin_state_keys and reaches the
    # exec node's merge.
    class _MessagesPluginState(BaseModel):
        messages: Annotated[list[AnyMessage], add_messages] = Field(default_factory=list)
        sentinel: bool = False

    state_cls = build_agent_state(_registry(delta_test=_MessagesPluginState))

    code = (
        "import meiva\n"
        "from langchain_core.messages import HumanMessage\n"
        "meiva.state_update['messages'] = [HumanMessage(content='plugin note', id='p1')]\n"
    )
    state = state_cls.model_validate(
        {"messages": [ai_message_with_code(code)], "halted": False, "delta_test__sentinel": True}
    )
    runtime, config = make_runtime_and_config(AsyncMock())

    cmd = await exec_node_impl(
        state,
        runtime,
        config,
        process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
    )

    update = command_update(cmd)
    msgs = update["messages"]
    assert is_object_list(msgs)
    assert len(msgs) == 2, f"expected ToolMessage + plugin message, got {msgs!r}"
    tool_message, plugin_message = msgs
    assert isinstance(tool_message, ToolMessage), (
        f"exec ToolMessage must be kept and FIRST: {tool_message!r}"
    )
    assert tool_message.tool_call_id == "call_1"
    assert isinstance(plugin_message, BaseMessage)
    assert plugin_message.id == "p1"
    assert plugin_message.content == "plugin note"


# ── Unit: state.<plugin> namespace view ───────────────────────────────────


def test_namespace_view_typo_name_raises_attribute_error():
    """Unregistered plugin name → AttributeError listing known plugin names — more fail-fast
    than silently returning an empty namespace, a typo in plugin name blows up immediately
    instead of later ns.foo AttributeError losing the root cause."""

    class Foo(BaseModel):
        x: int = 0

    class Bar(BaseModel):
        y: str = ""

    state_cls = build_agent_state(_registry(meiva_code=Foo, other=Bar))
    process_context.set_state(state_cls(messages=[], halted=False))

    with pytest.raises(AttributeError, match=r"meiva_code.*other"):
        nonexistent_namespace()


# ── Integration: exec_node full path ────────────────────────────────────────


def make_runtime_and_config(
    redis_client: AsyncMock,
    pins: Mapping[str, object] | None = None,
    *,
    agent_id: int = 42,
    hosted_resources: HostedTurnResources | None = None,
) -> tuple[Runtime[HarnessContext], RunnableConfig]:
    ctx = HarnessContext(
        meiva_home=resolve_meiva_home(),
        hosted_resources=hosted_resources,
        llm=MagicMock(),
        agent=fixture_slices(pins, default_reader=defaults()),
        identity=fixture_identity(agent_id),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
    )
    runtime = Runtime(context=ctx)
    config: RunnableConfig = {"configurable": {"thread_id": str(agent_id)}}
    return runtime, config


def ai_message_with_code(code: str) -> AIMessage:
    """Build an AIMessage with an execute_code tool_call — required by exec_node entry."""
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "execute_code",
                "args": {"code": code},
                "id": "call_1",
                "type": "tool_call",
            }
        ],
    )


async def test_exec_node_merges_plugin_state_update_into_command(tmp_path: Path):
    """user code writes meiva.state_update[key]=value → Command(update) contains key:value."""

    class _StateWithPlugin(BaseAgentState):
        plugin__counter: int = 0

    state = _StateWithPlugin(
        messages=[ai_message_with_code("import meiva\nmeiva.state_update['plugin__counter'] = 7")],
        halted=False,
        plugin__counter=0,
    )
    runtime, config = make_runtime_and_config(AsyncMock())

    cmd = await exec_node_impl(
        cast(BaseAgentState, state),
        runtime,
        config,
        process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
    )

    update = command_update(cmd)
    assert update.get("plugin__counter") == 7
    assert "messages" in update
    assert "halted" in update


async def test_exec_node_commits_a_core_field_the_sdk_writes(tmp_path: Path):
    """The SDK itself writes a few core channels: no plugin declares them and they still pass the
    key guard into Command(update)."""
    code = "import meiva\nmeiva.state_update['ended_with_reason'] = 'done'"
    state = BaseAgentState(messages=[ai_message_with_code(code)], halted=False)
    runtime, config = make_runtime_and_config(AsyncMock())

    cmd = await exec_node_impl(
        state,
        runtime,
        config,
        process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
    )

    assert command_update(cmd)["ended_with_reason"] == "done"


# ── Integration: state_update key validation fail-fast ───────────────────────────


# meiva:note
# `_BASE_STATE_FIELDS` is derived from BaseAgentState.model_fields, so the guard covers every
# base field, including the nested compact / memory sub-states. A plugin writing any of these
# via state_update without declaring it raises.
async def test_state_update_base_field_key_raises(tmp_path: Path) -> None:
    """plugin missing prefix typo writes base field name into state_update → ValueError
    immediately blows up. Without this check, Python dict literal **spread would overwrite,
    plugin silently clobbers framework's base channel (messages / halted / compact / memory)
    this turn, silently losing exec output or disrupting compact state machine."""

    state = BaseAgentState(
        messages=[ai_message_with_code("import meiva\nmeiva.state_update['halted'] = 'X'")],
        halted=False,
    )
    runtime, config = make_runtime_and_config(AsyncMock())

    with pytest.raises(ValueError, match=r"base field.*halted"):
        await exec_node_impl(
            state,
            runtime,
            config,
            process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
        )


async def test_state_update_unknown_key_raises(tmp_path: Path):
    """plugin writes unregistered key → ValueError listing known plugin fields, not
    entering Command(update=...) letting LangGraph silently drop."""

    class _State(BaseAgentState):
        plugin__known: int = 0

    state = _State(
        messages=[ai_message_with_code("import meiva\nmeiva.state_update['plugin__typo'] = 1")],
        halted=False,
        plugin__known=0,
    )
    runtime, config = make_runtime_and_config(AsyncMock())

    with pytest.raises(ValueError, match=r"unregistered key.*plugin__typo"):
        await exec_node_impl(
            cast(BaseAgentState, state),
            runtime,
            config,
            process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
        )


@pytest.mark.parametrize(
    ("key", "value"),
    [("plugin__counter", "'7'"), ("cwd", "7")],
)
async def test_state_update_rejects_wrong_field_types(tmp_path: Path, key: str, value: str) -> None:
    class _State(BaseAgentState):
        plugin__counter: int = 0

    code = f"import meiva\nmeiva.state_update[{key!r}] = {value}"
    state = _State(messages=[ai_message_with_code(code)], halted=False)
    runtime, config = make_runtime_and_config(AsyncMock())

    with pytest.raises(TypeError, match=rf"meiva[.]state_update.*{key}"):
        _ = await exec_node_impl(
            state,
            runtime,
            config,
            process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
        )


async def test_state_update_non_dict_raises_type_error(tmp_path: Path):
    """plugin inside the exec child sets meiva.state_update to None / list /
    str → TypeError, not silent (`or {}` fallback against AGENTS.md fail-fast)."""

    state = BaseAgentState(
        messages=[ai_message_with_code("import meiva\nmeiva.state_update = None")],
        halted=False,
    )
    runtime, config = make_runtime_and_config(AsyncMock())

    with pytest.raises(TypeError, match=r"plugin tampered with meiva.state_update"):
        await exec_node_impl(
            state,
            runtime,
            config,
            process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
        )


# ── Integration: cancel / lifecycle paths state_update still merges ──────────
#
# load-bearing invariant——the state delta a plugin writes during a cancel / terminate / restart
# turn (e.g. meiva_code__cwd halfway set to another location) MUST still be merged into
# Command.update, must not be lost just because it's not the happy path.
# Currently exec_node_impl implements capture plugin_state_update **after subscribe_interrupt
# exits**, shared with all _ExecResult branches through the common return Command entry, so these
# paths are all covered——but if untested, a future refactor that moves capture into the cancel case
# would cause a silent regression. The following three tests nail down this invariant.


# meiva:note
# ── exec-side system-note injection ────────────────
# AGENTS.md context notes are delivered in-memory inside the exec's messages
# delta — the exec node merges plugin-contributed messages AFTER the
# exec-result ToolMessage (the Anthropic-compat tool_use -> tool_result
# adjacency invariant forbids notes between the AIMessage and its ToolMessage;
# verified against the DeepSeek anthropic endpoint: "tool_use ids
# were found without tool_result blocks immediately after").


def messages_plugin_state_cls() -> type[BaseAgentState]:
    """The AgentState class of a registry whose test plugin declares the base `messages`
    channel, mirroring what meiva_code does in production (context
    notes ride the exec's messages delta)."""

    class _MessagesPluginState(BaseModel):
        messages: Annotated[list[AnyMessage], add_messages] = Field(default_factory=list)

    return build_agent_state(_registry(delta_test=_MessagesPluginState))


# meiva:note
# Production checkpoints written before `update_initiated` was dropped still carry that key in
# `channel_values`; the retired key is ignored on load, not an error.
async def test_checkpoint_with_retired_core_key_still_loads():
    from langgraph.checkpoint.base.id import uuid6

    async def node(state: BaseAgentState) -> dict[str, object]:
        return {"halted": True}

    builder = graph_builder(StateGraph(build_agent_state(_registry()), input_schema=GraphInput))
    builder.add_node("node", node)
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    saver = InMemorySaver()
    graph = builder.compile(saver)
    config: RunnableConfig = {"configurable": {"thread_id": "retired-key"}}
    await graph.ainvoke(GraphInput(messages=[HumanMessage(content="first")]), config)

    saved = await saver.aget_tuple(config)
    assert saved is not None
    checkpoint = saved.checkpoint.copy()
    checkpoint["id"] = str(uuid6())
    checkpoint["channel_values"] = {**checkpoint["channel_values"], "update_initiated": True}
    await saver.aput(saved.config, checkpoint, saved.metadata, {})

    result = await graph.ainvoke(GraphInput(messages=[HumanMessage(content="second")]), config)

    assert result["halted"] is True
    assert "update_initiated" not in result
    messages = result["messages"]
    assert is_object_list(messages)
    assert [m.content for m in messages if isinstance(m, BaseMessage)] == ["first", "second"]
