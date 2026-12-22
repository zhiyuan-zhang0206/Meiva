"""Passive memory recall (`meiva_harness/agent/graph/recall/memory_recall.py`).

Recall injects the notes the host's search scores at or above
`memory_recall_inject_threshold`, best first, at most `memory_recall_inject_max`, and presents
each as its pool-relative path, score, frontmatter description and matched passage. Tags are
left out: the injected note is a pointer, not a tag list. The description is empty when absent,
never synthesized from title/body, and is not truncated. Recall makes no model call of its own;
the scores come from the search result.
"""

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest
from langchain_core.messages import AnyMessage

import meiva_harness.agent.graph.recall.memory_recall as recall
from base.api_contracts.host.host_capability_wire import MemoryHit, MemorySearchRead, SearchMemory
from base.api_contracts.memory_search import (
    MEMORY_CONTEXT_MAX_BLOCKS,
    MEMORY_CONTEXT_MAX_SNIPPET_CHARS,
    MEMORY_SEARCH_MAX_EXCLUDE,
    MemoryContextBlock,
)
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_slices import AgentSlices, setting_default
from base.host.env.tests.configuration import defaults, fixture_slices
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from meiva.support.context import MeivaContext
from meiva.support.context.identity import AgentIdentity
from meiva.support.context.tests.agents import agent_uuid
from meiva.support.host_sdk import HostSDKRefusal, HostSDKRequest
from meiva.support.tests.host_sdk.host_sdk_stub import host_sdk_stub
from meiva_harness.agent.messages import InboundTimes, inbound_message
from meiva_harness.lm.providers.registry import build_model_catalog

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def memory_root(tmp_path: Path) -> Path:
    """The temp pool the on-disk sync check looks in."""
    return tmp_path


def _write_note(root: Path, rel: str, text: str) -> None:
    note = root / rel
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(text, encoding="utf-8")


def _result(
    path: str,
    *,
    score: float = 0.9,
    description: str = "",
    chunk: str = "",
    tags: tuple[str, ...] = (),
) -> MemoryHit:
    return MemoryHit(path=path, description=description, tags=tags, score=score, chunk=chunk)


class _Asked(NamedTuple):
    """What one search request asked the host for."""

    k: int
    exclude: frozenset[str]
    cosine_pregate: float | None
    context_blocks: tuple[MemoryContextBlock, ...]
    timeout: float | None
    purpose: str
    query: str


class _MemoryHost:
    def __init__(self) -> None:
        self.results: list[MemoryHit] = []
        self.asked: list[_Asked] = []
        self.refusal: HostSDKRefusal | None = None

    def answer(self, request: HostSDKRequest) -> MemorySearchRead | HostSDKRefusal:
        assert isinstance(request, SearchMemory)
        self.asked.append(
            _Asked(
                request.k,
                frozenset(request.exclude),
                request.cosine_pregate,
                request.context_blocks,
                request.deadline_seconds,
                request.purpose,
                request.query,
            )
        )
        if self.refusal is not None:
            return self.refusal
        return MemorySearchRead(hits=tuple(self.results))


@pytest.fixture
def search() -> _MemoryHost:
    return _MemoryHost()


def _set_search(search: _MemoryHost, results: list[MemoryHit]) -> list[_Asked]:
    search.results = results
    return search.asked


@pytest.fixture
def context(search: _MemoryHost) -> Iterator[MeivaContext]:
    with host_sdk_stub(search.answer) as stub:
        yield _context(environ=stub.environ)


def _conversation() -> list[AnyMessage]:
    return [
        inbound_message(
            content="how do I deploy the gateway",
            source="user",
            inbound_id=1,
            body_start=0,
            times=InboundTimes(arrived_at=None, picked_up_at=_PICKED_UP_AT),
        )
    ]


def _agent(**changes: object) -> AgentSlices:
    return fixture_slices(
        default_reader=defaults(**{"agent__passive_memory_recall_enabled": True, **changes})
    )


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS)


def _context(agent_id: int | None = None, *, environ: Mapping[str, str]) -> MeivaContext:
    return MeivaContext(
        identity=AgentIdentity(agent_id=agent_uuid(agent_id), owns_loop=True)
        if agent_id is not None
        else None,
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=_clock,
        environ=environ,
    )


async def _recall(
    context: MeivaContext,
    root: Path,
    injected: set[str] | None = None,
    injected_blocks: Mapping[str, str] | None = None,
    **changes: object,
) -> recall.PassiveRecall | None:
    return await recall.passive_memory_recall(
        _conversation(),
        context=context,
        agent=_agent(**changes),
        memory_root=root,
        injected_paths=injected or frozenset(),
        injected_blocks=injected_blocks,
    )


def _content(result: recall.PassiveRecall) -> str:
    content = result.note.content  # pyright: ignore[reportUnknownMemberType]
    assert isinstance(content, str)
    return content


# ── rendering ──


@pytest.mark.parametrize("timestamps_enabled", [False, True])
async def test_renders_path_score_description_and_matched_passage(
    memory_root: Path, context: MeivaContext, search: _MemoryHost, timestamps_enabled: bool
) -> None:
    _write_note(memory_root, "a.md", "note a")
    _write_note(memory_root, "sub/b.md", "note b")
    _set_search(
        search,
        [
            _result("a.md", score=0.83, description="deploy runbook", chunk="restart the gateway"),
            _result(
                "sub/b.md",
                score=0.81,
                description="gateway ports",
                chunk="line one\n\nline three",
            ),
        ],
    )

    assert context.agent is None
    result = await _recall(context, memory_root, general__message_timestamps=timestamps_enabled)

    assert result is not None
    content = _content(result)
    created = datetime.fromisoformat(
        str(object_mapping(result.note.additional_kwargs)["meiva_created_at"])
    )
    stamp = _clock().format_timestamp(created) + " " if timestamps_enabled else ""
    suffix = f" {stamp.strip()}" if stamp else ""
    assert content.startswith(f"<harness-notice>\nMemory{suffix}:\n\n")
    if not timestamps_enabled:
        assert not content.startswith("<harness-notice>\n[")
    assert "- a.md (score 0.83): deploy runbook\n  > restart the gateway" in content
    assert "- sub/b.md (score 0.81): gateway ports\n  > line one\n  >\n  > line three" in content
    assert content.index("a.md") < content.index("sub/b.md")
    assert result.paths == {"a.md", "sub/b.md"}


async def test_tags_are_not_rendered(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    _write_note(memory_root, "a.md", "note a")
    _set_search(
        search, [_result("a.md", description="d", chunk="c", tags=("type/user", "tech-ops"))]
    )

    result = await _recall(context, memory_root)

    assert result is not None
    assert "type/user" not in _content(result)
    assert "tech-ops" not in _content(result)


async def test_empty_description_is_not_synthesized(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """A hit with no frontmatter description renders no description -- recall does NOT fall back
    to the note's title or first body line (the injected note carries only what search returns)."""
    _write_note(memory_root, "c.md", "---\ntitle: A Human Title\n---\nfirst body line\n")
    _set_search(search, [_result("c.md", score=0.8, description="", chunk="")])

    result = await _recall(context, memory_root)

    assert result is not None
    content = _content(result)
    assert "- c.md (score 0.80)" in content.splitlines()
    assert "A Human Title" not in content
    assert "first body line" not in content


async def test_passage_equal_to_the_description_is_not_repeated(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """A description-line hit matched the description itself; the passage would only repeat it."""
    _write_note(memory_root, "a.md", "note a")
    _set_search(search, [_result("a.md", description="one-liner", chunk="one-liner")])

    result = await _recall(context, memory_root)

    assert result is not None
    assert _content(result).count("one-liner") == 1


async def test_description_and_passage_are_not_truncated(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    long_desc, long_chunk = "x" * 300, "y" * 1800
    _write_note(memory_root, "a.md", "note a")
    _set_search(search, [_result("a.md", description=long_desc, chunk=long_chunk)])

    result = await _recall(context, memory_root)

    assert result is not None
    assert f"{long_desc}\n  > {long_chunk}" in _content(result)


# ── threshold, cap, dedup ──


async def test_only_results_reaching_the_threshold_are_injected(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    for name in ("hi", "edge", "lo"):
        _write_note(memory_root, f"{name}.md", name)
    _set_search(
        search,
        [_result("hi.md", score=0.95), _result("edge.md", score=0.7), _result("lo.md", score=0.69)],
    )

    result = await _recall(context, memory_root, agent__memory_recall_inject_threshold=0.7)

    assert result is not None
    assert result.paths == {"hi.md", "edge.md"}


async def test_the_default_threshold_is_the_one_that_ships(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    # meiva:note
    # The Decision 2 calibrated default is 0.70: a note scoring 0.70 is injected and 0.69 is not.
    for name in ("edge", "lo"):
        _write_note(memory_root, f"{name}.md", name)
    _set_search(
        search,
        [_result("edge.md", score=0.70), _result("lo.md", score=0.69)],
    )

    result = await _recall(context, memory_root)

    assert result is not None
    assert result.paths == {"edge.md"}


async def test_nothing_is_injected_when_no_result_reaches_the_threshold(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """Vector search always returns something; a turn where nothing scores high enough
    injects nothing rather than the best of a weak lot."""
    _write_note(memory_root, "a.md", "note a")
    _set_search(search, [_result("a.md", score=0.3)])

    assert await _recall(context, memory_root) is None


async def test_the_cap_keeps_the_best_scores_whatever_order_search_returned(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    scores = {"a": 0.75, "b": 0.99, "c": 0.8, "d": 0.9}
    for name in scores:
        _write_note(memory_root, f"{name}.md", name)
    _set_search(search, [_result(f"{n}.md", score=s) for n, s in scores.items()])

    result = await _recall(context, memory_root, agent__memory_recall_inject_max=2)

    assert result is not None
    assert result.paths == {"b.md", "d.md"}
    content = _content(result)
    assert content.index("b.md") < content.index("d.md")


async def test_zero_cap_disables_injection_without_searching(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    asked = _set_search(search, [])

    assert await _recall(context, memory_root, agent__memory_recall_inject_max=0) is None
    assert asked == []


async def test_skips_path_not_synced_to_this_machine(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """Search can return a path this machine has not synced yet; the missing file is skipped
    rather than crashing on read, and does not use up a slot."""
    _write_note(memory_root, "here.md", "present")
    _set_search(search, [_result("not-yet.md", score=0.99), _result("here.md", score=0.8)])

    result = await _recall(context, memory_root, agent__memory_recall_inject_max=1)

    assert result is not None
    assert result.paths == {"here.md"}
    assert "not-yet.md" not in _content(result)


# ── what search is asked for ──


@pytest.mark.parametrize("already_count", [0, 3, 40, 500])
async def test_search_asks_for_the_cap_whatever_the_session_has_injected(
    memory_root: Path, already_count: int, context: MeivaContext, search: _MemoryHost
) -> None:
    """Notes injected earlier ride along as an exclusion list; the number of results asked for
    stays the cap, so the ranking work of one pass does not grow with the session's age."""
    injected = {f"n{i}.md" for i in range(already_count)}
    asked = _set_search(search, [])

    await _recall(context, memory_root, injected=injected, agent__memory_recall_inject_max=5)

    assert [(call.k, call.exclude) for call in asked] == [(5, frozenset(injected))]


async def test_search_is_bounded_by_the_recall_deadline(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """The search request carries the pass's budget, so the host stops searching when the
    pass has given up."""
    asked = _set_search(search, [])

    await _recall(context, memory_root, agent__memory_recall_deadline_seconds=2.5)

    assert [call.timeout for call in asked] == [2.5]


async def test_search_is_issued_for_recall_not_as_an_agent_search(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """The host answers a conversation from the semantic index alone, unlike an agent's query."""
    await _recall(context, memory_root)

    assert [call.purpose for call in search.asked] == ["recall"]
    assert "how do I deploy the gateway" in search.asked[0].query


def test_defaults_are_the_calibrated_values() -> None:
    # meiva:note
    # Two-stage Decision 2 defaults: raw cosine pre-gate 0.60, Decision 2 threshold 0.70, cap 6.
    assert setting_default("memory_recall_cosine_pregate") == 0.60
    assert setting_default("memory_recall_inject_threshold") == 0.7
    assert setting_default("memory_recall_inject_max") == 6


async def test_context_blocks_are_bounded_and_never_include_memory_md(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    _write_note(memory_root, "fresh.md", "fresh")
    _write_note(memory_root, "MEMORY.md", "index")
    _set_search(
        search,
        [
            _result("fresh.md", score=0.9, chunk="fresh snippet"),
            _result("MEMORY.md", score=0.95, chunk="index snippet"),
        ],
    )
    injected_blocks = {
        "MEMORY.md": "never forward index",
        "dir/index.md": "never forward sub-index",
        "blank.md": "   ",
        **{f"prior-{i}.md": f"snippet-{i}-" + ("x" * 1500) for i in range(15)},
    }

    result = await _recall(context, memory_root, injected_blocks=injected_blocks)

    assert result is not None
    assert result.blocks == {"fresh.md": "fresh snippet"}
    sent = search.asked[0]
    assert sent.cosine_pregate == 0.60
    assert len(sent.context_blocks) == MEMORY_CONTEXT_MAX_BLOCKS
    assert [block.path for block in sent.context_blocks] == [f"prior-{i}.md" for i in range(3, 15)]
    assert all(
        len(block.snippet) == MEMORY_CONTEXT_MAX_SNIPPET_CHARS for block in sent.context_blocks
    )
    assert all(
        block.path not in {"MEMORY.md", "dir/index.md", "blank.md"} for block in sent.context_blocks
    )


# ── search failure degrades, never propagates ──
# Recall runs in a before_llm hook, so an exception escaping this function does
# not just lose the recall — it unwinds the graph and ends the agent process.
# On 2026-08-07 an intermittent search error did exactly that to an agent.


async def test_a_request_out_of_the_host_bounds_degrades_and_logs_error(
    memory_root: Path,
    loguru_records: LogRecords,
    context: MeivaContext,
    search: _MemoryHost,
) -> None:
    """A window whose record outgrew the exclusion bound leaves the turn with no recall
    instead of killing it, and says so at error level: nobody designed that state."""
    injected = {f"n{i}.md" for i in range(MEMORY_SEARCH_MAX_EXCLUDE + 1)}

    assert await _recall(context, memory_root, injected=injected) is None
    assert search.asked == []

    (error,) = loguru_records.extras(level="ERROR")
    assert error["event"] == "passive_recall"


async def test_a_host_refusal_degrades_without_an_error_log(
    memory_root: Path,
    loguru_records: LogRecords,
    context: MeivaContext,
    search: _MemoryHost,
) -> None:
    """A host that cannot search now (no semantic index, sidecar down) is a self-clearing
    state, so recall degrades below error. There is no fallback to unscored results."""
    _write_note(memory_root, "a.md", "note a")
    search.refusal = HostSDKRefusal(reason="unavailable")

    assert await _recall(context, memory_root) is None
    assert len(search.asked) == 1
    assert loguru_records.messages("ERROR") == []


async def test_a_process_the_host_did_not_launch_does_not_search(memory_root: Path) -> None:
    assert await _recall(_context(environ={}), memory_root) is None


# ── gating ──


async def test_returns_none_when_disabled(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    assert await _recall(context, memory_root, agent__passive_memory_recall_enabled=False) is None
    assert search.asked == []


async def test_returns_none_when_no_query(
    memory_root: Path, context: MeivaContext, search: _MemoryHost
) -> None:
    """An empty conversation yields no query, so recall no-ops before searching."""
    asked = _set_search(search, [])

    result = await recall.passive_memory_recall(
        [], context=context, agent=_agent(), memory_root=memory_root
    )

    assert result is None
    assert asked == []


async def test_recall_logs_search_time_and_injected_count(
    memory_root: Path,
    loguru_records: LogRecords,
    context: MeivaContext,
    search: _MemoryHost,
) -> None:
    """The completed-pass event the `meiva_memory` panels read carries `search_ms` and `injected`."""
    _write_note(memory_root, "a.md", "note a")
    _set_search(search, [_result("a.md", score=0.9), _result("b.md", score=0.1)])

    await _recall(context, memory_root)

    (event,) = loguru_records.events("passive_recall")
    assert event["extra"]["injected"] == 1
    assert isinstance(event["extra"]["search_ms"], int)


async def test_each_explicit_context_reaches_its_own_host(memory_root: Path) -> None:
    """Two host calls dial the host each context names, without binding the shared SDK."""
    first, second = _MemoryHost(), _MemoryHost()
    with host_sdk_stub(first.answer) as one, host_sdk_stub(second.answer) as two:
        for ctx in (_context(11, environ=one.environ), _context(22, environ=two.environ)):
            assert (
                await recall.passive_memory_recall(
                    _conversation(), agent=_agent(), context=ctx, memory_root=memory_root
                )
                is None
            )
    assert (len(first.asked), len(second.asked)) == (1, 1)
