# meiva:link agent/graph/docs/harness-turn.md

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.preparation.external_context import build_grounded_handoff
from agent.preparation.prompt.context_notes import ongoing_context
from base import paths
from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults, fixture_slices
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.harness.handoff import Handoff, HandoffSection, HarnessContribution, instructions_path
from base.log import logger
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import (
    EMPTY,
    ExtensionRegistry,
    PluginContributions,
    PromptSection,
)
from base.paths import meiva_home, resolve_meiva_home
from meiva.tests.fixtures.pin_agent import snapshot_clients


def _context(
    ops_pool: AsyncConnectionPool | None,
    extensions: ExtensionRegistry = EMPTY,
    *,
    harness: Harness,
    agent_id: int | None = None,
    database_gate: ProcessDbGate,
) -> MeivaContext:
    return MeivaContext(
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        user_home=Path.home(),
        identity=AgentIdentity(agent_id=agent_id, owns_loop=True),
        clients=snapshot_clients(),
        harness=harness,
        ops_pool=ops_pool,
        llm=AsyncMock(),
        event_publisher=MagicMock(),
        agent=fixture_slices(None, default_reader=defaults()),
        extensions=extensions,
        db=Database.from_settings(gate=database_gate),
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=Clock.from_settings,
    )


def _instructions_file(agent_id: int = 42) -> Path:
    return paths.workspace_dir(agent_id, home=meiva_home()) / "meiva_instructions.md"


def _grounded_prompt(harness: Harness, database_gate: ProcessDbGate, agent_id: int = 42) -> str:
    ctx = _context(None, harness=harness, agent_id=agent_id, database_gate=database_gate)
    return build_grounded_handoff(ctx, agent_id=agent_id).render()


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX])
def test_external_harness_handoff_includes_plugin_sections_ongoing_and_updates_on_disk(
    harness: Harness,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    tid = create_agent(db_conn)

    def custom_section(_slices: AgentSlices, *, catalog: ModelCatalog) -> str:
        del catalog
        return "# Custom Plugin Section\n\nFollow the cluster workflow."

    registry = ExtensionRegistry(
        (
            (
                "demo",
                PluginContributions(system_prompt_sections=(PromptSection(custom_section),)),
            ),
        )
    )
    ctx = _context(aops_pool, registry, harness=harness, agent_id=tid, database_gate=database_gate)
    workspace = paths.workspace_dir(tid, home=meiva_home())
    ongoing = "Check the persisted cold-start work."
    _ = (workspace / "ongoing.md").write_text(f"## Doing\n- {ongoing}")

    handoff = build_grounded_handoff(ctx, agent_id=tid)
    ongoing_text = ongoing_context(ctx, tid)
    assert ongoing_text is not None
    handoff = replace(handoff, instruction=f"{handoff.instruction}\n\n{ongoing_text}")
    head_text = handoff.render()
    assert all(
        s in head_text
        for s in (
            f"# Role & Operating Context — Agent #{tid}",
            "meiva.self",
            "# Custom Plugin Section",
            ongoing,
        )
    )

    updated_ctx = replace(
        ctx,
        agent=fixture_slices({"fast_acknowledgement": True}, default_reader=defaults()),
    )
    _ = build_grounded_handoff(updated_ctx, agent_id=tid)
    on_disk = instructions_path(workspace).read_text()
    assert ongoing not in on_disk
    assert "one brief visible confirmation" in on_disk
    assert "Skip low-information opening acknowledgements" not in on_disk


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
def test_grounded_handoff_saves_instructions_and_names_the_file_it_wrote(
    harness: Harness,
    database_gate: ProcessDbGate,
) -> None:
    prompt = _grounded_prompt(harness, database_gate)

    path = _instructions_file()
    saved = path.read_text(encoding="utf-8")
    assert saved.startswith("# Role & Operating Context — Agent #42")
    assert "## Standing Instructions" in saved and "also saved at" not in saved
    assert prompt.startswith(saved.rstrip())
    pointer = prompt[len(saved.rstrip()) :]
    assert f"`{path}`" in pointer and "before doing anything else" in pointer
    assert path.name not in {"CLAUDE.md", "AGENTS.md", "GEMINI.md"}


def test_the_next_handoff_overwrites_the_file_with_the_current_instructions(
    database_gate: ProcessDbGate,
) -> None:
    path = _instructions_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("STALE INSTRUCTIONS", encoding="utf-8")

    _ = _grounded_prompt(Harness.CLAUDE_CODE, database_gate)

    assert "STALE" not in path.read_text(encoding="utf-8")


def test_a_harness_switch_writes_the_new_instructions_in_the_same_file(
    database_gate: ProcessDbGate,
) -> None:
    claude_prompt = _grounded_prompt(Harness.CLAUDE_CODE, database_gate)
    claude_saved = _instructions_file().read_text(encoding="utf-8")
    codex_prompt = _grounded_prompt(Harness.CODEX, database_gate)
    codex_saved = _instructions_file().read_text(encoding="utf-8")

    assert "Codex Computer Use" not in claude_saved and "Codex Computer Use" in codex_saved
    assert f"`{_instructions_file()}`" in claude_prompt
    assert f"`{_instructions_file()}`" in codex_prompt
    assert codex_prompt.startswith(codex_saved.rstrip())


@pytest.mark.parametrize(
    ("harness", "provider", "codex_guidance", "gemini_calibration"),
    [
        (Harness.CODEX, "gpt", True, False),
        (Harness.CODEX, "unregistered", True, False),
        (Harness.ANTIGRAVITY, "gemini", False, True),
        (Harness.ANTIGRAVITY, "claude", False, False),
        (Harness.CLAUDE_CODE, "claude", False, False),
    ],
)
def test_grounded_handoff_selects_conduct_for_the_launched_harness_and_model(
    harness: Harness,
    provider: str,
    codex_guidance: bool,
    gemini_calibration: bool,
    database_gate: ProcessDbGate,
) -> None:
    ctx = _context(None, harness=harness, agent_id=42, database_gate=database_gate)
    model = next(
        (name for name, spec in ctx.require_catalog().models.items() if spec.provider == provider),
        "unknown-model",
    )
    assert (model == "unknown-model") is (provider == "unregistered")
    ctx = replace(
        ctx,
        agent=fixture_slices({"llm_model": model}, default_reader=defaults()),
    )

    rendered = build_grounded_handoff(ctx, agent_id=42).render()
    saved = _instructions_file().read_text(encoding="utf-8")
    for instruction in (rendered, saved):
        assert instruction.count("# Working with the user in Codex") == int(codex_guidance)
        assert ("carry forward the user's prior approval" in instruction) is codex_guidance
        assert ("otherwise state Y directly" in instruction) is codex_guidance
        assert ("match confidence to the evidence" in instruction) is gemini_calibration
        assert ("carry forward the findings it leaves intact" in instruction) is gemini_calibration
        assert ("trusted peer" in instruction) is gemini_calibration
        assert ("[description](/absolute/path)" in instruction) is gemini_calibration
        assert "Do or delegate authorized next steps this turn" in instruction


def test_disabling_user_tone_keeps_codex_task_guidance(database_gate: ProcessDbGate) -> None:
    ctx = _context(None, harness=Harness.CODEX, agent_id=42, database_gate=database_gate)
    ctx = replace(
        ctx,
        agent=fixture_slices(None, default_reader=defaults(agent__prompt_user_tone_enabled=False)),
    )

    rendered = build_grounded_handoff(ctx, agent_id=42).render()

    assert "# Working with the user in Codex" in rendered
    assert "otherwise state Y directly" not in rendered


def test_a_failed_write_leaves_the_pointer_out_and_logs_a_warning(
    database_gate: ProcessDbGate,
) -> None:
    _instructions_file(4243).mkdir(parents=True)
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        prompt = _grounded_prompt(Harness.CLAUDE_CODE, database_gate, 4243)
    finally:
        logger.remove(sink)

    assert "also saved at" not in prompt and "## Standing Instructions" in prompt
    assert any("handoff_instructions_file_failed" in w or "Could not save" in w for w in warnings)


def test_claude_code_handoff_and_instructions_file_include_visibility_why_while_others_omit_it(
    database_gate: ProcessDbGate,
) -> None:
    claude_prompt = _grounded_prompt(Harness.CLAUDE_CODE, database_gate, agent_id=4245)
    claude_saved = _instructions_file(4245).read_text(encoding="utf-8")

    for doc in (claude_prompt, claude_saved):
        visibility = doc.split("## Visibility syntax\n\n", 1)[1].split(
            "\n\n## When to surface to the user", 1
        )[0]
        assert "terminal-style final summary" in visibility
        assert "via `meiva.agents.send_message`" in doc
        assert "MEIVA_HIDE_FROM_USER" in visibility

    for other_id, other in ((4246, Harness.CODEX), (4247, Harness.ANTIGRAVITY)):
        other_prompt = _grounded_prompt(other, database_gate, agent_id=other_id)
        other_saved = _instructions_file(other_id).read_text(encoding="utf-8")
        assert "terminal-style final summary" not in other_prompt
        assert "terminal-style final summary" not in other_saved


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
def test_grounded_handoff_preserves_contributed_memory_section_across_harnesses(
    harness: Harness,
    unit_home: Path,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    tid = create_agent(db_conn)
    chinese_hard_rule = "## \u26a0\ufe0f \u8bed\u8a00\uff1a\u6240\u6709\u8f93\u51fa\u7528\u4e2d\u6587\uff08\u786c\u7ea6\u675f\uff09"

    def build_section(doc: Handoff) -> HandoffSection:
        return HandoffSection(
            "Meiva Memory",
            (
                f"### Shared Memory Index (`{doc.home}/vault/memory/MEMORY.md`)",
                chinese_hard_rule,
                f"### Personal Memory Index (`{doc.workspace}/memory/MEMORY.md`)",
                "- [Focus](focus.md) - Active work",
            ),
        )

    registry = ExtensionRegistry(
        (
            (
                "memory_test",
                PluginContributions(
                    harness_contributions=(
                        HarnessContribution(
                            harnesses=frozenset(
                                {Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY}
                            ),
                            sections=(build_section,),
                        ),
                    )
                ),
            ),
        )
    )
    base_ctx = _context(
        aops_pool,
        registry,
        harness=harness,
        agent_id=tid,
        database_gate=database_gate,
    )
    ctx = replace(base_ctx, meiva_home=unit_home)

    handoff = build_grounded_handoff(ctx, agent_id=tid)
    saved = instructions_path(paths.workspace_dir(tid, home=unit_home)).read_text(encoding="utf-8")
    for rendered in (handoff.render(), saved):
        assert "## Meiva Memory" in rendered
        assert chinese_hard_rule in rendered
        assert "- [Focus](focus.md) - Active work" in rendered
        assert "## Standing Instructions" in rendered
