from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from langchain_core.messages import AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.agents.messages.inbound import ClaimedInbound
from base.api_contracts.harness.values import OpenQuestion, QuestionType, TextQuestion
from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.tests.langgraph_views import command_update
from meiva.support.context import MeivaContext, MeivaHarnessHostPrompt
from meiva.support.context.tests.agents import fixture_identity
from meiva.support.packages.skills.tests.homes import start_without_builtins
from meiva_harness.agent.graph._init_context import init_context_node
from meiva_harness.agent.graph.hooks.framework import framework_hooks
from meiva_harness.agent.state import AgentState, ContextReset
from meiva_harness.lm.providers.registry import build_model_catalog


def _install_skill(home: Path, name: str, description: str) -> None:
    path = start_without_builtins(home) / name
    path.mkdir(parents=True)
    _ = (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nBODY\n", encoding="utf-8"
    )


async def test_meiva_harness_host_establishes_and_rebuilds_the_standing_head(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "host-workspace"
    workspace.mkdir()
    home = tmp_path / "node"
    home.mkdir()

    _install_skill(home, "shared-skill", "Skill already indexed by the SDK.")

    config: RunnableConfig = {"configurable": {"thread_id": "7"}}
    clock = system_clock()

    async def claim(*, ending: bool) -> list[ClaimedInbound]:
        del ending
        raise AssertionError("building context must not claim input")

    async def open_questions() -> list[OpenQuestion]:
        return [
            OpenQuestion(
                id=1,
                title="Host-local open question",
                content=None,
                question=TextQuestion(type=QuestionType.TEXT),
            )
        ]

    ctx = MeivaContext(
        meiva_home=home,
        user_home=tmp_path,
        environ={},
        identity=replace(fixture_identity(7), workspace=workspace),
        agent=fixture_slices(
            {"skills_to_inject_into_system_prompt": ["*"]}, default_reader=defaults()
        ),
        catalog=build_model_catalog(home=home),
        clock_factory=lambda: clock,
        claim_meiva_harness_inbox=claim,
        meiva_harness_host_prompt=MeivaHarnessHostPrompt(open_questions),
    )
    runtime = Runtime(context=ctx)

    missing_prompt = Runtime(context=replace(ctx, meiva_harness_host_prompt=None))
    with pytest.raises(RuntimeError, match="requires standing context"):
        _ = await init_context_node(AgentState(), missing_prompt, config)

    first = await init_context_node(AgentState(), runtime, config)
    established = command_update(first)
    first_messages = cast("list[AnyMessage]", established["messages"])
    assert established["cwd"] == str(workspace)
    assert "Skill already indexed by the SDK." in first_messages[0].text
    assert [m.additional_kwargs.get("meiva_note_tag") for m in first_messages] == [
        None,
        "exec_timeout",
    ]
    assert all("Host-local open question" not in message.text for message in first_messages)

    _install_skill(home, "late-skill", "Late capability")
    drift = framework_hooks()["before_turn"][-1]
    update = await drift(AgentState.model_validate(established), runtime, config)
    assert update is not None
    assert "late_skill" in str(update)

    rebuilt = await init_context_node(
        AgentState(context_reset=ContextReset(tail=[HumanMessage(content="summary")])),
        runtime,
        config,
    )
    rebuilt_messages = cast("list[AnyMessage]", command_update(rebuilt)["messages"])
    assert "Late capability" in rebuilt_messages[0].text
    assert rebuilt_messages[-2].text == "summary"
    assert "Host-local open question" in rebuilt_messages[-1].text
    assert "read from your host state" in rebuilt_messages[-1].text
