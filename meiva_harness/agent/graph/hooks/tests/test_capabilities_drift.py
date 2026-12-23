"""The `# Capabilities` index is a snapshot; the skill catalog under it is not.

`init_context` renders the index into the SystemMessage once per context window,
while `meiva.skills.names()` re-scans the filesystem on every call. These pin the
mechanism that keeps the two from drifting apart without waiting for a
compaction: the membership snapshot recorded at build time, the diff against it,
and the one note that names what appeared.

Skills are faked by running in a per-test unit home (`unit_home`), same shape as
meiva_harness/agent/graph/tests/prompt/test_capabilities_index.py.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base import paths
from base.agents.prompt.skill_selection import indexed_skill_identifiers
from base.api_contracts.harness.values import NoteTag
from base.clock.tests.fakes import system_clock
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home
from meiva.support.context import MeivaContext
from meiva_harness.agent.graph.hooks.capabilities import newly_installed_skills
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_host import as_meiva_harness_host
from meiva_harness.agent.state import AgentState, CapabilitiesState
from meiva_harness.input_composer.prompt.live import skill_view
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.builtin_skills import builtin_identifiers
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning

ENVIRON = dict(os.environ)
# The code tree's built-in skills sit in every live catalog; the assertions below name only the
# skills each test installs.
BUILTINS = builtin_identifiers()

_CONFIG: RunnableConfig = {"configurable": {"thread_id": "1042"}}


def _slices(pins: Mapping[str, object] | None = None) -> AgentSlices:
    return fixture_slices(
        {"skills_to_inject_into_system_prompt": ["*"], **(pins or {})},
        default_reader=defaults(),
    )


# meiva:link meiva_harness/agent/graph/docs/system-prompt/capability-index-freshness.md
def _runtime(
    *,
    hosted: bool,
    pins: Mapping[str, object] | None = None,
    catalog: ModelCatalog | None = None,
) -> Runtime[MeivaContext]:
    ctx = MeivaContext(
        meiva_home=meiva_home(),
        agent=_slices(pins),
        catalog=catalog or build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
        environ=ENVIRON,
    )
    return Runtime(context=as_meiva_harness_host(ctx, meiva_home()) if hosted else ctx)


@pytest.fixture
def skills_dir(unit_home: Path) -> Path:
    d = paths.skills_dir(unit_home)
    d.mkdir()
    return d


def _install(root: Path, name: str, desc: str) -> None:
    """Drop a skill onto disk the way an install does — mid-session, with no
    notification to any running agent."""
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n\nBODY\n", encoding="utf-8"
    )


def _state(indexed: set[str] | None) -> AgentState:
    return AgentState(capabilities=CapabilitiesState(indexed=indexed))


def _notes(update: Mapping[str, object]) -> list[AnyMessage]:
    return cast("list[AnyMessage]", update["messages"])


def _snapshot(update: Mapping[str, object]) -> CapabilitiesState:
    return cast("CapabilitiesState", update["capabilities"])


async def _run_hook(
    indexed: set[str] | None,
    *,
    pins: Mapping[str, object] | None = None,
) -> dict[str, object] | None:
    return await newly_installed_skills(
        _state(indexed),
        _runtime(hosted=True, pins=pins),
        _CONFIG,
    )  # type: ignore[arg-type]


# ── the note ──


async def test_hook_names_the_new_skill_in_the_index_line_shape(skills_dir: Path) -> None:
    """The note has to read as more of the `# Capabilities` listing, so it uses
    the same `- \\`meiva.skills.<path>\\` — description` line the index does."""
    _install(skills_dir, "alpha", "Alpha desc")
    snapshot = indexed_skill_identifiers(
        skill_view(_slices().prompt, home=meiva_home(), environ=ENVIRON)
    )
    _install(skills_dir, "beta", "Beta desc")

    update = await _run_hook(snapshot)

    assert update is not None
    (note,) = _notes(update)
    assert note.additional_kwargs["meiva_note_tag"] == NoteTag.NEW_SKILLS.value
    assert "- `meiva.skills.beta` — Beta desc" in note.content
    assert "alpha" not in note.content


async def test_hook_advances_the_snapshot_so_one_install_is_named_once(skills_dir: Path) -> None:
    _install(skills_dir, "alpha", "Alpha desc")
    snapshot = indexed_skill_identifiers(
        skill_view(_slices().prompt, home=meiva_home(), environ=ENVIRON)
    )
    _install(skills_dir, "beta", "Beta desc")

    update = await _run_hook(snapshot)
    assert update is not None
    advanced = _snapshot(update).indexed
    assert advanced is not None
    assert advanced - BUILTINS == {"alpha", "beta"}

    assert await _run_hook(advanced) is None


async def test_no_snapshot_adopts_the_live_catalog_without_announcing_it(skills_dir: Path) -> None:
    """A checkpoint written before the snapshot field existed. What that agent's
    standing SystemMessage lists is unknowable here, so the whole catalog must
    not be announced as newly installed."""
    _install(skills_dir, "alpha", "Alpha desc")
    _install(skills_dir, "beta", "Beta desc")

    update = await _run_hook(None)

    assert update is not None
    assert "messages" not in update
    assert _snapshot(update).indexed == {"alpha", "beta"} | BUILTINS


# ── the two turns that write nothing ──


async def test_hook_defers_when_a_compaction_will_replace_the_window(skills_dir: Path) -> None:
    """Real drift, but a compaction fires the same before_llm pass — so nothing
    may be written at all.

    `add_messages` applies compaction's `REMOVE_ALL` and THEN the append, so a
    note written here is the sole survivor of the wipe, and `init_context` (whose
    only trigger is an empty `messages`) would read that one note as an intact
    history and drop the parked summary. meiva_harness/agent/graph/tests/test_init_context.py drives
    that composition end to end; this pins the predicate the defer is gated on.
    """
    _install(skills_dir, "alpha", "Alpha desc")
    snapshot = indexed_skill_identifiers(
        skill_view(_slices().prompt, home=meiva_home(), environ=ENVIRON)
    )
    _install(skills_dir, "beta", "Beta desc")
    over_the_ceiling: list[AnyMessage] = [
        SystemMessage(content="<sys>"),
        *(HumanMessage(content="x" * 1000, id=f"h{i}") for i in range(5)),
    ]
    state = AgentState(messages=over_the_ceiling, capabilities=CapabilitiesState(indexed=snapshot))

    assert (
        await newly_installed_skills(
            state,
            _runtime(
                hosted=True,
                catalog=with_compact_tuning(build_model_catalog(home=meiva_home()), ceiling=1),
            ),
            _CONFIG,
        )
        is None
    )  # type: ignore[arg-type]

    # Deferring is not silencing: the same state with no compaction predicted
    # still names beta, so the guard is the only thing suppressing it.
    update = await newly_installed_skills(state, _runtime(hosted=True), _CONFIG)  # type: ignore[arg-type]
    assert update is not None
    assert "meiva.skills.beta" in _notes(update)[0].content
