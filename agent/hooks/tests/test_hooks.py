"""agent/hooks runner behavior guard.

Test the runner's merge semantics, Command(goto=) routing (including hook override), fail-fast
exception propagation and activation attribution. A hook is a `Hook` subclass instance; the runner
is built from `(plugin, hook)` pairs in run order and calls each with `hook(state, runtime,
config)` (instance is callable). Plugins declare hooks through `PluginContributions`, the framework's
own come from `framework_hooks()`.
"""

from unittest.mock import MagicMock

import pytest
from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from agent.hooks import Hook, make_hook_runner
from agent.nodes import NodeName
from agent.state import AgentState
from base.agents.context import MeivaContext
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.agent_slices import AgentSlices
from base.log.tests.log_records import LogRecords
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.activation import PLUGIN_ACTIVATION_EVENT
from base.packages.plugins.extensions import ExtensionRegistry, PluginContributions
from base.paths import meiva_home


def _runner(*hooks: Hook, plugin: str | None = None, name: str = "before_llm"):
    """A runner over `hooks`, all attributed to `plugin` (None = framework hooks)."""
    return make_hook_runner(
        name,  # pyright: ignore[reportArgumentType]
        "exec" if name == "before_exec" else "llm",
        [(plugin, hook) for hook in hooks],
    )


# ── Test hook subclasses ──────────────────────────────────────────────────
# Small `Hook` subclasses standing in for plugin hooks. `_ReturnHook` and
# `_RecordHook` carry their behavior as instance state (the dict to return, the
# tag + shared list to append to) — the "instances carry config/state" property
# the class design buys.


class _ReturnHook(Hook):
    """Returns a fixed update dict (or None) every call."""

    def __init__(self, result: dict[str, object] | None) -> None:
        self._result = result

    async def __call__(
        self, state: AgentState, runtime: Runtime[MeivaContext], config: RunnableConfig, /
    ) -> dict[str, object] | None:
        return self._result


class _RecordHook(Hook):
    """Appends `tag` to a shared list on each call; contributes no update."""

    def __init__(self, tag: str, calls: list[str]) -> None:
        self._tag = tag
        self._calls = calls

    async def __call__(
        self, state: AgentState, runtime: Runtime[MeivaContext], config: RunnableConfig, /
    ) -> dict[str, object] | None:
        self._calls.append(self._tag)
        return None


# meiva:note
# A runner pass's update, narrowed: LangGraph types `Command.update` as `Any`, and a hook update is
# `dict[str, object]` (the channel values differ by key).
def _state_update(cmd: Command[NodeName]) -> dict[str, object]:
    update = cmd.update
    assert is_object_dict(update)
    return update


# meiva:note
# The `messages` arm of an update as messages. `add_messages` answers whatever the hooks wrote, so
# each element is checked rather than assumed.
def _messages_of(update: dict[str, object]) -> list[BaseMessage]:
    written = update["messages"]
    assert is_object_list(written)
    messages = [message for message in written if isinstance(message, BaseMessage)]
    assert len(messages) == len(written)
    return messages


def _empty_state() -> AgentState:
    return AgentState(messages=[], halted=False)


def _empty_runtime(database_gate: ProcessDbGate) -> Runtime[MeivaContext]:
    """Test runtime — MeivaContext fields are all mocks, hook doesn't touch them is fine."""
    ctx = MeivaContext(
        ops_pool=None,
        llm=MagicMock(),
        event_publisher=MagicMock(),
        agent=AgentSlices.resolve(default_reader=defaults()),
        db=Database.from_settings(gate=database_gate),
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=Clock.from_settings,
    )
    return Runtime(context=ctx)


def _empty_config() -> RunnableConfig:
    """Minimal config with agent_id=1 — hook doesn't read it, but aligns with business node three-arg signature."""
    return {"configurable": {"thread_id": "1"}}


async def test_runner_pass_through_when_no_hooks(database_gate: ProcessDbGate):
    """No hooks — runner returns Command(update={}, goto=default_next)."""
    cmd = await _runner()(
        _empty_state(), _empty_runtime(database_gate=database_gate), _empty_config()
    )
    assert isinstance(cmd, Command)
    assert cmd.update == {}
    assert cmd.goto == "llm"


async def test_runner_calls_all_hooks_in_given_order(database_gate: ProcessDbGate):
    """Multiple hooks — run in the order the runner was handed them, sequentially."""
    calls: list[str] = []
    runner = _runner(_RecordHook("a", calls), _RecordHook("b", calls))

    await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert calls == ["a", "b"]


async def test_runner_same_key_co_write_raises(database_gate: ProcessDbGate):
    """Two hooks write same key in one pass — fail-loud RuntimeError, naming both hooks (each `Hook.name`, default class name) + conflict key. Old last-wins silent merge would let one hook's `messages` silently overwrite another's (compaction full replace swallowing sibling's note is concrete scenario), so changed to raise; hooks sharing a node must sequence themselves (sibling defers when the other wants to write)."""

    class _HookFirst(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[MeivaContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            return {"halted": True}

    class _HookSecond(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[MeivaContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            return {"halted": False}  # same key co-write -> raise

    with pytest.raises(RuntimeError, match=r"both wrote key 'halted'") as exc:
        await _runner(_HookFirst(), _HookSecond())(
            _empty_state(), _empty_runtime(database_gate=database_gate), _empty_config()
        )
    # Error must name both hooks (class names) to facilitate locating coordination bug
    assert "_HookFirst" in str(exc.value)
    assert "_HookSecond" in str(exc.value)


async def test_runner_reducer_key_co_write_allowed(database_gate: ProcessDbGate):
    """Two hooks write same key with reducer (like messages) in one pass — allowed to merge, no raise. add_messages reducer ensures both hooks' messages are appended."""
    runner = _runner(
        _ReturnHook({"messages": [HumanMessage(content="from hook a")]}),
        _ReturnHook({"messages": [HumanMessage(content="from hook b")]}),
    )

    cmd = await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    # Both messages should be in the update (reducer merged them)
    msgs = _messages_of(_state_update(cmd))
    assert [m.content for m in msgs] == ["from hook a", "from hook b"]


async def test_runner_no_reducer_key_co_write_still_raises(database_gate: ProcessDbGate):
    """Key without reducer (like halted) still raises when both hooks write simultaneously — silent clobber protection unchanged."""
    runner = _runner(_ReturnHook({"halted": True}), _ReturnHook({"halted": False}))

    with pytest.raises(RuntimeError, match=r"both wrote key 'halted'"):
        await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())


async def test_runner_co_write_unknown_key_raises(database_gate: ProcessDbGate):
    """Key not in state schema (like typo) even if appears in both hooks simultaneously will raise — unknown key has no reducer, co-write is a bug."""
    runner = _runner(_ReturnHook({"typo_field": 1}), _ReturnHook({"typo_field": 2}))

    with pytest.raises(RuntimeError, match=r"both wrote key 'typo_field'"):
        await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())


async def test_runner_disjoint_keys_merge(database_gate: ProcessDbGate):
    """Two hooks write disjoint keys — normally merge into one update, no raise."""
    runner = _runner(_ReturnHook({"halted": True}), _ReturnHook({"goto": "exec"}))

    cmd = await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert cmd.goto == "exec"
    assert cmd.update == {"halted": True}


async def test_runner_skips_none_returns(database_gate: ProcessDbGate):
    """observation hook returns None — runner skips, not merged into update."""
    runner = _runner(_ReturnHook(None), _ReturnHook({"halted": True}))

    cmd = await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert cmd.update == {"halted": True}


async def test_hook_can_override_goto(database_gate: ProcessDbGate):
    """hook update sets 'goto' → runner uses it instead of default_next.
    'goto' does not enter update fields (popped), used only for routing."""
    runner = _runner(_ReturnHook({"goto": "claim", "halted": True}))

    cmd = await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert cmd.goto == "claim"
    assert cmd.update == {"halted": True}  # goto was popped, only halted remains


async def test_runner_propagates_hook_exceptions(database_gate: ProcessDbGate):
    """fail-fast — hook raises error lets graph explode, no catch."""

    class _BoomHook(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[MeivaContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            raise RuntimeError("plugin bug")

    runner = _runner(_BoomHook())
    with pytest.raises(RuntimeError, match="plugin bug"):
        await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())


def test_registry_routes_each_hook_to_its_declared_point():
    """A plugin's declared hooks come back at exactly the point they were declared on, tagged with
    the plugin, and an undeclared point is empty — no cross-connection between points."""
    h1 = _ReturnHook(None)
    h2 = _ReturnHook(None)
    registry = ExtensionRegistry(
        (("demo", PluginContributions(before_llm=(h1,), before_exec=(h2,))),)
    )

    assert list(registry.hooks("before_llm")) == [("demo", h1)]
    assert list(registry.hooks("before_exec")) == [("demo", h2)]
    assert list(registry.hooks("after_exec")) == []
    assert list(registry.hooks("after_init")) == []


async def test_runner_is_a_function_of_the_hooks_it_was_built_with(database_gate: ProcessDbGate):
    """The hook list is read once, at build: changing the source list afterwards does not change
    what the already-built runner runs. The registry is a value, not a live global."""
    calls: list[str] = []
    source: list[tuple[str | None, Hook]] = [(None, _RecordHook("built", calls))]
    runner = make_hook_runner("before_llm", "llm", source)

    source.append((None, _RecordHook("late", calls)))
    await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert calls == ["built"]


async def test_hook_can_read_agent_id_from_config(database_gate: ProcessDbGate):
    """hook reads agent_id via config — verifies LangGraph automatically passes config into hook."""
    from base.agents.context import agent_id_from_config

    seen: list[int] = []

    class _CaptureTid(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[MeivaContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            seen.append(agent_id_from_config(config))
            return None

    runner = _runner(_CaptureTid())
    await runner(
        _empty_state(),
        _empty_runtime(database_gate=database_gate),
        {"configurable": {"thread_id": "42"}},
    )
    assert seen == [42]


# ── activation telemetry (an earlier issue) ────────────────────────────────────────


def _activations(loguru_records: LogRecords) -> list[tuple[str, str, str, str]]:
    return [
        (
            r["extra"]["plugin"],
            r["extra"]["surface"],
            r["extra"]["identifier"],
            r["extra"]["detail"],
        )
        for r in loguru_records.events(PLUGIN_ACTIVATION_EVENT)
    ]


async def test_plugin_hook_state_update_records_activation(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """A plugin hook that returned a state update acted on the turn — the record
    names the keys it wrote, which is also how the `state` surface is covered
    (plugin state writes travel through hook returns)."""
    await _runner(_ReturnHook({"halted": True}), plugin="myplugin")(
        _empty_state(), _empty_runtime(database_gate=database_gate), _empty_config()
    )
    assert _activations(loguru_records) == [
        ("myplugin", "hooks", "before_llm", "_ReturnHook wrote halted")
    ]


async def test_each_hook_is_attributed_to_the_plugin_it_was_paired_with(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """The plugin name rides the `(plugin, hook)` pair, so two plugins' hooks at one edge are
    attributed separately, and a framework hook (None) between them records nothing."""
    runner = make_hook_runner(
        "before_llm",
        "llm",
        [
            ("alpha", _ReturnHook({"goto": "exec"})),
            (None, _ReturnHook({"halted": True})),
            ("beta", _ReturnHook({"messages": []})),
        ],
    )

    await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert [(plugin, detail) for plugin, _, _, detail in _activations(loguru_records)] == [
        ("alpha", "_ReturnHook wrote goto"),
        ("beta", "_ReturnHook wrote messages"),
    ]


async def test_plugin_hook_returning_none_records_nothing(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """Pure observation stays free — a None return is not an activation."""
    await _runner(_ReturnHook(None), plugin="myplugin")(
        _empty_state(), _empty_runtime(database_gate=database_gate), _empty_config()
    )
    assert _activations(loguru_records) == []


async def test_framework_hook_records_nothing(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """Framework hooks carry no plugin name, so they are absent from the attribution
    ledger and from activation telemetry alike."""
    await _runner(_ReturnHook({"halted": True}))(
        _empty_state(), _empty_runtime(database_gate=database_gate), _empty_config()
    )
    assert _activations(loguru_records) == []


async def test_activation_key_matches_the_ledger_entry(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """The whole point of reusing `(plugin, surface, identifier)`: an activation
    joins onto the `Contribution` the same declaration yields, with no second
    identifier space to keep in sync."""
    hook = _ReturnHook({"halted": True})
    registry = ExtensionRegistry((("myplugin", PluginContributions(before_exec=(hook,))),))
    ledger = registry.records("myplugin")

    runner = make_hook_runner("before_exec", "exec", list(registry.hooks("before_exec")))
    await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())
    assert [(c.plugin, c.surface, c.identifier) for c in ledger] == [
        (plugin, surface, identifier)
        for plugin, surface, identifier, _ in _activations(loguru_records)
    ]


async def test_runner_emits_one_hook_timing_event_per_pass(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """Every hook-runner pass logs one `hook_timing` event carrying per-hook
    durations — the sub-span replacement that makes a slow before_llm /
    before_exec node attributable to its hook from the events alone (the
    node span has no sub-spans and is otherwise a black box)."""
    runner = _runner(_RecordHook("a", []), _ReturnHook({"halted": True}))

    await runner(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())

    timing = loguru_records.extras(event="hook_timing")
    assert len(timing) == 1
    for fragment in ("hook before_llm", "_RecordHook", "_ReturnHook"):
        assert len(loguru_records.extras(event="hook_timing", message=fragment)) == 1
    hook_ms = timing[0]["hook_ms"]
    assert is_object_dict(hook_ms)
    assert set(hook_ms) == {"_RecordHook", "_ReturnHook"}
    assert all(isinstance(ms, float) and ms >= 0 for ms in hook_ms.values())


async def test_runner_skips_hook_timing_on_empty_pass(
    loguru_records: LogRecords, database_gate: ProcessDbGate
):
    """No hooks → no `hook_timing` event (an empty pass has nothing
    to attribute; the event would be pure noise)."""
    await _runner()(_empty_state(), _empty_runtime(database_gate=database_gate), _empty_config())

    assert loguru_records.extras(event="hook_timing") == []
