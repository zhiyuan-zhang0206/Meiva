from unittest.mock import MagicMock

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.support.context import MeivaContext
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.providers.registry import build_model_catalog


class _OkHook(Hook):
    async def __call__(
        self,
        state: AgentState,
        runtime: Runtime[MeivaContext],
        config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        return {"halted": True}


class _NamedHook(Hook):
    @property
    def name(self) -> str:
        return "custom-label"

    async def __call__(
        self,
        state: AgentState,
        runtime: Runtime[MeivaContext],
        config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        return None


def _runtime() -> Runtime[MeivaContext]:
    ctx = MeivaContext(
        llm=MagicMock(),
        agent=fixture_slices(default_reader=defaults()),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
    )
    return Runtime(context=ctx)


def test_base_hook_cannot_be_instantiated():
    cls: type = Hook
    try:
        cls()
    except TypeError:
        return
    raise AssertionError("instantiating abstract Hook should raise TypeError")


def test_subclass_without_call_cannot_be_instantiated():
    class _Incomplete(Hook):
        pass

    cls: type = _Incomplete
    try:
        cls()
    except TypeError:
        return
    raise AssertionError("subclass missing __call__ should be abstract")


async def test_concrete_hook_is_callable_and_returns_update():
    hook = _OkHook()
    assert isinstance(hook, Hook)
    result = await hook(
        AgentState(messages=[], halted=False),
        _runtime(),
        {"configurable": {"thread_id": "1"}},
    )
    assert result == {"halted": True}


def test_name_defaults_to_class_name():
    assert _OkHook().name == "_OkHook"


def test_name_is_overridable():
    assert _NamedHook().name == "custom-label"
