"""Meiva code plugin cases: read wrap hash dedup primary path blocks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Protocol, cast

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

import meiva
from base.paths import agent_workspace_path
from meiva.sdk_surface.context.process import process_context
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import ExtensionRegistry
from meiva.support.context.identity import AgentIdentity
from meiva.support.context.tests.agents import agent_uuid
from meiva.tests.fixtures.exec_slot import unbind_exec_turn
from meiva_harness.agent.state import BaseAgentState, build_agent_state
from meiva_harness.features.code import agent_runtime
from meiva_harness.features.code.tests.test_meiva_code_plugin import (
    get_injected_context_notes,
    make_state_with_cwd,
)
from meiva_harness.features.code.tests.test_meiva_code_plugin import (
    load_meiva_code_plugin as load_meiva_code_plugin,
)


def _cwd_runtime(home: Path, agent_id: int = 11) -> Runtime[MeivaContext]:
    uuid = agent_uuid(agent_id)
    workspace = agent_workspace_path(home, uuid)
    workspace.mkdir(parents=True, exist_ok=True)
    return Runtime(
        context=MeivaContext(
            identity=AgentIdentity(uuid, owns_loop=True, workspace=workspace),
            meiva_home=home,
            user_home=Path.home(),
        )
    )


class _GraphSnapshot(Protocol):
    values: dict[str, object]


class _CompiledGraph(Protocol):
    def ainvoke(
        self,
        input: dict[str, object],
        config: RunnableConfig,
        *,
        context: MeivaContext,
    ) -> Awaitable[dict[str, object]]: ...

    def aget_state(self, config: RunnableConfig) -> Awaitable[_GraphSnapshot]: ...


class _StateGraphBuilder(Protocol):
    def add_node(
        self,
        node: str,
        action: Callable[[BaseAgentState, Runtime[MeivaContext]], Awaitable[dict[str, object]]],
        *,
        input_schema: type[BaseAgentState],
    ) -> object: ...

    def add_edge(self, start_key: str, end_key: str) -> object: ...
    def compile(self, *, checkpointer: MemorySaver) -> _CompiledGraph: ...


@pytest.fixture
def no_sdk_context() -> Iterator[None]:
    held = cast(object, getattr(meiva, "context", None))
    process_context.unbind_context()
    try:
        yield
    finally:
        if held is not None:
            assert isinstance(held, MeivaContext)
            process_context.bind_context(held)


async def test_after_init_initializes_each_host_workspace_without_sdk_slot(
    unit_home: Path, no_sdk_context: None
):
    """A new cwd channel is initialized from Runtime and persisted by LangGraph."""
    state_cls = build_agent_state(ExtensionRegistry((("meiva_code", agent_runtime.contribute()),)))
    hook = agent_runtime.ValidateCwdAfterInitHook()

    async def after_init(
        state: BaseAgentState, runtime: Runtime[MeivaContext]
    ) -> dict[str, object]:
        assert not hasattr(meiva, "context")
        return await hook(state, runtime, None) or {}

    # LangGraph's model-schema typing omits the partial channel dictionaries used at invoke.
    builder = cast(_StateGraphBuilder, StateGraph(state_cls, context_schema=MeivaContext))
    _ = builder.add_node("after_init", after_init, input_schema=state_cls)
    _ = builder.add_edge(START, "after_init")
    _ = builder.add_edge("after_init", END)
    graph = builder.compile(checkpointer=MemorySaver())
    contexts = [_cwd_runtime(unit_home, aid).context for aid in (11, 22)]
    configs: list[RunnableConfig] = [{"configurable": {"thread_id": str(aid)}} for aid in (11, 22)]
    results = await asyncio.gather(
        *(
            graph.ainvoke({"turn_active": False}, config, context=ctx)
            for config, ctx in zip(configs, contexts, strict=True)
        )
    )
    assert [result["cwd"] for result in results] == [
        str(agent_workspace_path(unit_home, agent_uuid(aid))) for aid in (11, 22)
    ]
    for aid, config, ctx in zip((11, 22), configs, contexts, strict=True):
        snapshot = await graph.aget_state(config)
        assert snapshot.values["cwd"] == str(agent_workspace_path(unit_home, agent_uuid(aid)))
        await graph.ainvoke({"turn_active": False}, config, context=ctx)
    home = str(Path.home())
    await graph.ainvoke({"cwd": home}, configs[0], context=contexts[0])
    resumed = await graph.ainvoke({"turn_active": False}, configs[0], context=contexts[0])
    assert resumed["cwd"] == home
    assert not hasattr(meiva, "context")


async def test_after_init_no_agent_initializes_home(unit_home: Path, no_sdk_context: None):
    """An eval context without an agent persists its documented HOME cwd."""
    identity = AgentIdentity(None, owns_loop=False)
    runtime = Runtime(
        context=MeivaContext(identity=identity, meiva_home=unit_home, user_home=Path.home())
    )
    state_cls = build_agent_state(ExtensionRegistry((("meiva_code", agent_runtime.contribute()),)))
    state = state_cls(messages=[], halted=False)
    result = await agent_runtime.ValidateCwdAfterInitHook()(state, runtime, None)
    assert result == {"cwd": str(Path.home())}
    assert not hasattr(meiva, "context")


def test_read_wrap_empty_agents_md_not_recorded(tmp_path: Path):
    """An empty AGENTS.md along the path must not be recorded as a context file,
    so no empty system note reaches the agent."""
    repo = tmp_path / "repo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    target = sub / "foo.py"
    target.write_text("# code")

    agents_md = repo / "AGENTS.md"
    # Empty file — exists but has no content
    agents_md.write_text("")

    process_context.set_state(make_state_with_cwd(str(sub)))
    process_context.set_state_update({})
    try:
        result = meiva.files.read(str(target))
        assert result == "# code"
        # Must not inject the empty context file
        notes = get_injected_context_notes(meiva.state_update)
        assert len(notes) == 0, f"empty AGENTS.md must not be injected, got: {notes}"
    finally:
        unbind_exec_turn()


async def test_after_init_hook_falls_back_when_cwd_missing(tmp_path: Path, unit_home: Path):
    """When persisted cwd no longer exists (worktree deleted etc.), the
    after_init hook falls back to the agent's workspace and persists the
    new logical cwd without changing the Python process cwd."""
    from meiva_harness.features.code.agent_runtime import ValidateCwdAfterInitHook

    nonexistent = str(tmp_path / "nonexistent-dir")
    fallback_dir = str(agent_workspace_path(unit_home, agent_uuid(9999)))

    process_cwd = Path.cwd()
    hook = ValidateCwdAfterInitHook()
    state = make_state_with_cwd(nonexistent)

    result = await hook(state, _cwd_runtime(unit_home, 9999), None)

    # Hook returned a state update that overwrites the stale cwd.
    assert result is not None
    assert result["cwd"] == fallback_dir
    assert Path(fallback_dir).is_dir()
    assert Path.cwd() == process_cwd


async def test_after_init_rehomes_when_inherited_cwd_is_another_agents_workspace(
    unit_home: Path,
):
    from meiva_harness.features.code.agent_runtime import ValidateCwdAfterInitHook

    source_workspace = agent_workspace_path(unit_home, agent_uuid(2101))
    source_workspace.mkdir(parents=True)
    own_workspace = agent_workspace_path(unit_home, agent_uuid(6720))

    result = await ValidateCwdAfterInitHook()(
        make_state_with_cwd(str(source_workspace)), _cwd_runtime(unit_home, 6720), None
    )

    assert result == {"cwd": str(own_workspace)}


async def test_after_init_rehomes_through_a_symlink_into_another_agents_workspace(
    unit_home: Path, tmp_path: Path
):
    from meiva_harness.features.code.agent_runtime import ValidateCwdAfterInitHook

    source_workspace = agent_workspace_path(unit_home, agent_uuid(2101))
    source_workspace.mkdir(parents=True)
    link = tmp_path / "shortcut"
    link.symlink_to(source_workspace, target_is_directory=True)

    result = await ValidateCwdAfterInitHook()(
        make_state_with_cwd(str(link)), _cwd_runtime(unit_home, 6720), None
    )

    assert result == {"cwd": str(agent_workspace_path(unit_home, agent_uuid(6720)))}


async def test_after_init_keeps_an_inherited_project_cwd(tmp_path: Path, unit_home: Path):
    from meiva_harness.features.code.agent_runtime import ValidateCwdAfterInitHook

    repo = tmp_path / "repo"
    repo.mkdir()

    result = await ValidateCwdAfterInitHook()(
        make_state_with_cwd(str(repo)), _cwd_runtime(unit_home, 6720), None
    )

    assert result is None


async def test_after_init_keeps_own_workspace_and_its_subdirectories(unit_home: Path):
    from meiva_harness.features.code.agent_runtime import ValidateCwdAfterInitHook

    own_subdirectory = agent_workspace_path(unit_home, agent_uuid(6720)) / "notes"
    own_subdirectory.mkdir(parents=True)
    hook = ValidateCwdAfterInitHook()

    assert (
        await hook(make_state_with_cwd(str(own_subdirectory)), _cwd_runtime(unit_home, 6720), None)
        is None
    )
    assert (
        await hook(
            make_state_with_cwd(str(agent_workspace_path(unit_home, agent_uuid(6720)))),
            _cwd_runtime(unit_home, 6720),
            None,
        )
        is None
    )
