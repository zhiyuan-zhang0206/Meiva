import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from pydantic import BaseModel

from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.tests.langgraph_views import command_update
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import ExtensionRegistry, FeatureContributions, HookPoint
from meiva.support.context.tests.agents import fixture_identity
from meiva_harness.agent.graph.hooks.framework import framework_hooks, hooks_at
from meiva_harness.agent.hooks import Hook, make_hook_runner
from meiva_harness.agent.hooks.repair import repair_dangling_tool_pairing, unpaired_tool_calls
from meiva_harness.agent.state import (
    BaseAgentState,
    PluginStateHandle,
    build_agent_state,
    guarded_add_messages,
)


class NoticeState(BaseModel):
    noticed: bool = False


class NoticeHook(Hook):
    def __init__(self, plugin: str) -> None:
        self.handle = PluginStateHandle(NoticeState, plugin)
        self.observed: list[tuple[tuple[str | None, ...], int, bool]] = []

    async def __call__(
        self,
        state: BaseAgentState,
        runtime: Runtime[MeivaContext],
        config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        noticed = self.handle.view(state).noticed
        self.observed.append(
            (
                tuple(message.id for message in state.messages),
                len(unpaired_tool_calls(state.messages)),
                noticed,
            )
        )
        if noticed:
            return None
        return {
            "messages": [HumanMessage(content="New skill is available", id="plugin-note")],
            **self.handle.delta({"noticed": True}),
        }


def assert_repaired_notice(committed: BaseAgentState, notice: NoticeHook) -> None:
    assert any(message.id == "plugin-note" for message in committed.messages)
    assert notice.handle.view(committed).noticed is True
    assert unpaired_tool_calls(committed.messages) == []
    assert [
        message.tool_call_id for message in committed.messages if isinstance(message, ToolMessage)
    ] == ["call-1"]


async def test_repair_preserves_the_plugin_note_and_state_across_turns() -> None:
    notice = NoticeHook("notice")
    extensions = ExtensionRegistry(
        (("notice", FeatureContributions(state=(NoticeState,), before_turn=(notice,))),)
    )
    state = build_agent_state(extensions)(
        messages=[
            HumanMessage(content="Use the tool", id="user-input"),
            AIMessage(
                content="",
                id="dangling-call",
                tool_calls=[{"name": "execute_code", "args": {"code": "pass"}, "id": "call-1"}],
            ),
        ]
    )
    before = state.model_dump()
    hooks = [
        (plugin, hook)
        for plugin, hook in hooks_at("before_turn", extensions)
        if hook is notice or hook is repair_dangling_tool_pairing
    ]
    run = make_hook_runner("before_turn", "llm", hooks)
    runtime = Runtime(
        context=MeivaContext(
            identity=fixture_identity(1),
            agent=fixture_slices(default_reader=defaults()),
            clock_factory=system_clock,
        )
    )
    config: RunnableConfig = {"configurable": {"thread_id": "1"}}

    command = await run(state, runtime, config)
    update = command_update(command)
    messages = guarded_add_messages(state.messages, update["messages"])
    committed = state.model_copy(update={**update, "messages": messages})

    assert_repaired_notice(committed, notice)
    assert command.goto == "llm"
    assert state.model_dump() == before
    assert notice.observed == [(("user-input", "dangling-call"), 1, False)]

    second = await run(committed, runtime, config)
    assert second.update == {}
    assert second.goto == "llm"
    assert notice.handle.view(committed).noticed is True
    assert sum(message.id == "plugin-note" for message in committed.messages) == 1
    assert notice.observed[-1] == (tuple(message.id for message in committed.messages), 0, True)


@pytest.mark.parametrize("point", ["before_turn"])
def test_only_repair_precedes_plugins_and_every_other_order_is_preserved(point: HookPoint) -> None:
    first, second, third = (NoticeHook(name) for name in ("first", "second", "third"))
    extensions = ExtensionRegistry(
        (
            ("alpha", FeatureContributions(before_turn=(first, second))),
            ("beta", FeatureContributions(before_turn=(third,))),
        )
    )
    hooks = hooks_at(point, extensions)
    plugins = [("alpha", first), ("alpha", second), ("beta", third)]
    framework = framework_hooks()[point]
    assert [(owner, hook) for owner, hook in hooks if owner is not None] == plugins
    assert [type(hook) for owner, hook in hooks if owner is None] == [
        type(hook) for hook in framework
    ]
    assert hooks[0] == (None, repair_dangling_tool_pairing)
    assert sum(hook is repair_dangling_tool_pairing for _, hook in hooks) == 1
    assert hooks[1:4] == plugins
    assert all(owner is None for owner, _ in hooks[4:])
