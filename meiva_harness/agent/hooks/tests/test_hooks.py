"""meiva_harness/agent/hooks runner behavior guard.

Test the runner's merge semantics, Command(goto=) routing (including hook override), fail-fast
exception propagation and activation attribution. A hook is a `Hook` subclass instance; the runner
is built from `(plugin, hook)` pairs in run order and calls each with `hook(state, runtime,
config)` (instance is callable). Plugins declare hooks through `FeatureContributions`, the framework's
own come from `framework_hooks()`.
"""

from unittest.mock import MagicMock

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from base.tests.agent_identity import fixture_identity
from base.tests.langgraph_views import command_update, update_messages
from meiva_harness.agent.hooks import Hook, make_hook_runner
from meiva_harness.agent.state import AgentState
from meiva_harness.context.extensions.activation import PLUGIN_ACTIVATION_EVENT
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.providers.registry import build_model_catalog


def _runner(*hooks: Hook, plugin: str | None = None, name: str = "before_turn"):
    """A runner over `hooks`, all attributed to `plugin` (None = framework hooks)."""
    return make_hook_runner(
        name,  # pyright: ignore[reportArgumentType]
        "llm",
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
        self, state: AgentState, runtime: Runtime[HarnessContext], config: RunnableConfig, /
    ) -> dict[str, object] | None:
        return self._result


class _RecordHook(Hook):
    """Appends `tag` to a shared list on each call; contributes no update."""

    def __init__(self, tag: str, calls: list[str]) -> None:
        self._tag = tag
        self._calls = calls

    async def __call__(
        self, state: AgentState, runtime: Runtime[HarnessContext], config: RunnableConfig, /
    ) -> dict[str, object] | None:
        self._calls.append(self._tag)
        return None


def _empty_state() -> AgentState:
    return AgentState(messages=[], halted=False)


def _empty_runtime() -> Runtime[HarnessContext]:
    """Test runtime — HarnessContext fields are all mocks, hook doesn't touch them is fine."""
    ctx = HarnessContext(
        identity=fixture_identity(1),
        llm=MagicMock(),
        agent=fixture_slices(default_reader=defaults()),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
    )
    return Runtime(context=ctx)


def _empty_config() -> RunnableConfig:
    """Minimal config with agent_id=1 — hook doesn't read it, but aligns with business node three-arg signature."""
    return {"configurable": {"thread_id": "1"}}


async def test_runner_pass_through_when_no_hooks():
    """No hooks — runner returns Command(update={}, goto=default_next)."""
    cmd = await _runner()(_empty_state(), _empty_runtime(), _empty_config())
    assert isinstance(cmd, Command)
    assert cmd.update == {}
    assert cmd.goto == "llm"


async def test_runner_calls_all_hooks_in_given_order():
    """Multiple hooks — run in the order the runner was handed them, sequentially."""
    calls: list[str] = []
    runner = _runner(_RecordHook("a", calls), _RecordHook("b", calls))

    await runner(_empty_state(), _empty_runtime(), _empty_config())
    assert calls == ["a", "b"]


async def test_runner_same_key_co_write_raises():
    """Two hooks write same key in one pass — fail-loud RuntimeError, naming both hooks (each `Hook.name`, default class name) + conflict key. Old last-wins silent merge would let one hook's `messages` silently overwrite another's (compaction full replace swallowing sibling's note is concrete scenario), so changed to raise; hooks sharing a node must sequence themselves (sibling defers when the other wants to write)."""

    class _HookFirst(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[HarnessContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            return {"halted": True}

    class _HookSecond(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[HarnessContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            return {"halted": False}  # same key co-write -> raise

    with pytest.raises(RuntimeError, match=r"both wrote key 'halted'") as exc:
        await _runner(_HookFirst(), _HookSecond())(
            _empty_state(), _empty_runtime(), _empty_config()
        )
    # Error must name both hooks (class names) to facilitate locating coordination bug
    assert "_HookFirst" in str(exc.value)
    assert "_HookSecond" in str(exc.value)


async def test_runner_reducer_key_co_write_allowed():
    """Two hooks write same key with reducer (like messages) in one pass — allowed to merge, no raise. add_messages reducer ensures both hooks' messages are appended."""
    runner = _runner(
        _ReturnHook({"messages": [HumanMessage(content="from hook a")]}),
        _ReturnHook({"messages": [HumanMessage(content="from hook b")]}),
    )

    cmd = await runner(_empty_state(), _empty_runtime(), _empty_config())
    # Both messages should be in the update (reducer merged them)
    msgs = update_messages(command_update(cmd))
    assert [m.content for m in msgs] == ["from hook a", "from hook b"]


async def test_hook_can_override_goto():
    """hook update sets 'goto' → runner uses it instead of default_next.
    'goto' does not enter update fields (popped), used only for routing."""
    runner = _runner(_ReturnHook({"goto": "claim", "halted": True}))

    cmd = await runner(_empty_state(), _empty_runtime(), _empty_config())
    assert cmd.goto == "claim"
    assert cmd.update == {"halted": True}  # goto was popped, only halted remains


async def test_runner_propagates_hook_exceptions():
    """fail-fast — hook raises error lets graph explode, no catch."""

    class _BoomHook(Hook):
        async def __call__(
            self, state: AgentState, runtime: Runtime[HarnessContext], config: RunnableConfig, /
        ) -> dict[str, object] | None:
            raise RuntimeError("plugin bug")

    runner = _runner(_BoomHook())
    with pytest.raises(RuntimeError, match="plugin bug"):
        await runner(_empty_state(), _empty_runtime(), _empty_config())


# ── activation telemetry ────────────────────────────────────────


def _activations(loguru_records: LogRecords) -> list[tuple[str, str, str, str]]:
    return [
        (
            str(r["extra"]["plugin"]),
            str(r["extra"]["surface"]),
            str(r["extra"]["identifier"]),
            str(r["extra"]["detail"]),
        )
        for r in loguru_records.events(PLUGIN_ACTIVATION_EVENT)
    ]


async def test_each_hook_is_attributed_to_the_plugin_it_was_paired_with(loguru_records: LogRecords):
    """The plugin name rides the `(plugin, hook)` pair, so two plugins' hooks at one edge are
    attributed separately, and a framework hook (None) between them records nothing."""
    runner = make_hook_runner(
        "before_turn",
        "llm",
        [
            ("alpha", _ReturnHook({"goto": "exec"})),
            (None, _ReturnHook({"halted": True})),
            ("beta", _ReturnHook({"messages": []})),
        ],
    )

    await runner(_empty_state(), _empty_runtime(), _empty_config())
    assert [(plugin, detail) for plugin, _, _, detail in _activations(loguru_records)] == [
        ("alpha", "_ReturnHook wrote goto"),
        ("beta", "_ReturnHook wrote messages"),
    ]
