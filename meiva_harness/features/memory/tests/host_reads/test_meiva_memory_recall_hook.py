# meiva:note
# The passive-recall hook's trigger gate and per-window record (`features/memory/agent_runtime.py`).
# The hook runs for real against a host SDK listener and note files under a unit home, so the gate
# shows as the requests the host did or did not receive. The search and filter pipeline
# is owned by `meiva_harness/agent/graph/tests/prompt/test_memory_recall.py`.
from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

import pytest
from langchain_core.messages import AIMessage, AnyMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from base.api_contracts.host.host_capability_wire import MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock
from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, memory_dir
from base.paths.home import resolve_meiva_home
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import EMPTY
from meiva.support.host_sdk import HostSDKRefusal
from meiva_harness.agent.messages import InboundTimes, inbound_message
from meiva_harness.agent.state import CompactState, MemoryState, build_agent_state
from meiva_harness.features.memory import agent_runtime
from meiva_harness.features.memory.tests.host_reads.conftest import HostReads
from meiva_harness.lm.catalog import ModelCatalog

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


pytestmark = pytest.mark.usefixtures("unit_home")

_HOOK = agent_runtime.passive_memory_recall_before_llm


def _hit(path: str) -> MemoryHit:
    return MemoryHit(path=path, description="", tags=(), score=0.9, chunk="")


def _answer(host: HostReads, *paths: str) -> None:
    for path in paths:
        note = memory_dir(home=meiva_home()) / path
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("note", encoding="utf-8")
    host.searches = [tuple(_hit(path) for path in paths)]


def _state(messages: list[AnyMessage], **fields: Any):
    return build_agent_state(EMPTY)(messages=messages, **fields)


def _runtime(catalog: ModelCatalog, host: HostReads, **pins: Any) -> Runtime[MeivaContext]:
    return Runtime(
        context=MeivaContext(
            agent=fixture_slices(
                {"passive_memory_recall_enabled": True, **pins}, default_reader=defaults()
            ),
            catalog=catalog,
            environ=host.environ,
            clock_factory=system_clock,
            meiva_home=resolve_meiva_home(),
        )
    )


def _inbound(source: str) -> AnyMessage:
    return inbound_message(
        content="hello",
        source=source,
        inbound_id=1,
        body_start=0,
        times=InboundTimes(arrived_at=None, picked_up_at=_PICKED_UP_AT),
    )


def _excluded(host: HostReads) -> list[set[str]]:
    return [set(request.exclude) for request in host.search_requests()]


@pytest.mark.parametrize(
    "source",
    ["user", "agent:402", "schedule:7", "system"],
    ids=["user", "agent", "schedule", "system"],
)
async def test_fires_on_real_inbound_sources(
    source: str, model_catalog: ModelCatalog, host: HostReads
) -> None:
    _answer(host, "a.md")
    state = _state([AIMessage(content="prev", id="a0"), _inbound(source)])

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert len(host.received) == 1
    assert result is not None
    memory = result["memory"]
    assert isinstance(memory, MemoryState)
    assert "a.md" in memory.injected_paths


@pytest.mark.parametrize(
    "source",
    ["watcher:3", "shell:9"],
    ids=["watcher", "shell"],
)
async def test_skips_machine_wakeups(
    source: str, model_catalog: ModelCatalog, host: HostReads
) -> None:
    _answer(host, "a.md")
    state = _state([AIMessage(content="prev", id="a0"), _inbound(source)])

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert host.received == []
    assert result is None


async def test_fires_when_a_real_inbound_sits_among_wakeups(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    _answer(host, "a.md")
    state = _state(
        [
            AIMessage(content="prev", id="a0"),
            _inbound("watcher:3"),
            _inbound("agent:402"),
        ]
    )

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert len(host.received) == 1
    assert result is not None


async def test_a_host_refusal_leaves_the_turn_running(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    host.searches = [HostSDKRefusal(reason="unavailable")]
    state = _state([AIMessage(content="prev", id="a0"), _inbound("user")])

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert result is None
    assert len(host.received) == 1


async def test_recall_deadline_exceeded_skips_recall_this_turn(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    release = threading.Event()
    host.hold = release
    host.searches = [(_hit("late.md"),)]
    state = _state([AIMessage(content="prev", id="a0"), _inbound("user")])
    runtime = _runtime(model_catalog, host, memory_recall_deadline_seconds=0.05)

    try:
        assert await _HOOK(state, runtime, RunnableConfig()) is None
    finally:
        release.set()


async def test_no_inbound_tail_is_a_noop(model_catalog: ModelCatalog, host: HostReads) -> None:
    _answer(host, "a.md")
    state = _state([AIMessage(content="idle", id="a0")])

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert host.received == []
    assert result is None


async def test_a_disabled_feature_never_searches(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    _answer(host, "a.md")
    state = _state([AIMessage(content="prev", id="a0"), _inbound("user")])
    runtime = _runtime(model_catalog, host, passive_memory_recall_enabled=False)

    assert await _HOOK(state, runtime, RunnableConfig()) is None
    assert host.received == []


async def test_the_record_is_kept_while_the_window_is_unchanged(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    _answer(host, "a.md")
    state = _state(
        [AIMessage(content="prev", id="a0"), _inbound("user")],
        memory=MemoryState(injected_paths={"seen.md"}, window=1),
        compact=CompactState(version=1),
    )

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert _excluded(host) == [{"seen.md"}]
    assert result is not None
    assert result["memory"] == MemoryState(injected_paths={"a.md"}, window=1)


async def test_a_compaction_summarizes_the_injected_notes_away_so_none_is_excluded(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    _answer(host, "a.md")
    state = _state(
        [AIMessage(content="prev", id="a0"), _inbound("user")],
        memory=MemoryState(injected_paths={f"note-{i}.md" for i in range(2088)}),
        compact=CompactState(version=3),
    )

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert _excluded(host) == [set()]
    assert result is not None
    assert result["memory"] == MemoryState(injected_paths={"a.md"}, window=3)


async def test_a_compaction_resets_the_record_even_when_nothing_is_recalled(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    host.searches = [()]
    state = _state(
        [AIMessage(content="prev", id="a0"), _inbound("user")],
        memory=MemoryState(injected_paths={"old.md"}, window=0),
        compact=CompactState(version=2),
    )

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert _excluded(host) == [set()]
    assert result == {"memory": MemoryState(window=2)}


async def test_a_compaction_resets_the_record_on_a_turn_that_does_not_recall(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    state = _state(
        [AIMessage(content="prev", id="a0"), _inbound("watcher:3")],
        memory=MemoryState(injected_paths={"old.md"}, window=0),
        compact=CompactState(version=1),
    )

    result = await _HOOK(state, _runtime(model_catalog, host), RunnableConfig())

    assert host.received == []
    assert result == {"memory": MemoryState(window=1)}


async def test_after_a_compaction_only_notes_injected_since_are_excluded(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    for name in ("a.md", "b.md", "c.md"):
        (memory_dir(home=meiva_home()) / name).parent.mkdir(parents=True, exist_ok=True)
        (memory_dir(home=meiva_home()) / name).write_text("note", encoding="utf-8")
    host.searches = [(_hit(name),) for name in ("a.md", "b.md", "c.md")]
    runtime = _runtime(model_catalog, host)
    state_cls = build_agent_state(EMPTY)

    async def recall_pass(state: Any) -> dict[str, Any] | None:
        return await _HOOK(state, runtime, RunnableConfig())

    async def compaction(_state: Any) -> dict[str, Any]:
        return {"compact": CompactState(version=1)}

    graph: Any = StateGraph(state_cls)
    steps = [
        ("recall_one", recall_pass),
        ("compact", compaction),
        ("recall_two", recall_pass),
        ("recall_three", recall_pass),
    ]
    previous = START
    for name, node in steps:
        graph.add_node(name, node)
        graph.add_edge(previous, name)
        previous = name
    graph.add_edge(previous, END)

    final = state_cls.model_validate(
        await graph.compile().ainvoke(
            state_cls(messages=[AIMessage(content="prev", id="a0"), _inbound("user")])
        )
    )

    assert _excluded(host) == [set(), set(), {"b.md"}]
    assert final.memory == MemoryState(injected_paths={"b.md", "c.md"}, window=1)


async def test_injected_blocks_accumulate_within_window_and_reset_on_compaction(
    model_catalog: ModelCatalog, host: HostReads
) -> None:
    for name in ("a.md", "b.md", "c.md"):
        (memory_dir(home=meiva_home()) / name).parent.mkdir(parents=True, exist_ok=True)
        (memory_dir(home=meiva_home()) / name).write_text(f"body {name}", encoding="utf-8")
    host.searches = [
        (MemoryHit(path=name, description="", tags=(), score=0.9, chunk=f"snippet {name}"),)
        for name in ("a.md", "b.md", "c.md")
    ]
    runtime = _runtime(model_catalog, host)
    state_cls = build_agent_state(EMPTY)

    async def recall_pass(state: Any) -> dict[str, Any] | None:
        return await _HOOK(state, runtime, RunnableConfig())

    async def compaction(_state: Any) -> dict[str, Any]:
        return {"compact": CompactState(version=1)}

    graph: Any = StateGraph(state_cls)
    steps = [
        ("recall_one", recall_pass),
        ("recall_two", recall_pass),
        ("compact", compaction),
        ("recall_three", recall_pass),
    ]
    previous = START
    for name, node in steps:
        graph.add_node(name, node)
        graph.add_edge(previous, name)
        previous = name
    graph.add_edge(previous, END)

    final = state_cls.model_validate(
        await graph.compile().ainvoke(
            state_cls(messages=[AIMessage(content="prev", id="a0"), _inbound("user")])
        )
    )

    requests = host.search_requests()
    assert [req.context_blocks for req in requests] == [
        (),
        (MemoryContextBlock(path="a.md", snippet="snippet a.md"),),
        (),
    ]
    assert final.memory == MemoryState(
        injected_paths={"c.md"},
        injected_blocks={"c.md": "snippet c.md"},
        window=1,
    )
