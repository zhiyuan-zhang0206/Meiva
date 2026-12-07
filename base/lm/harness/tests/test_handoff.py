from __future__ import annotations

from dataclasses import fields
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.lm.harness import ClusterFact, EntryPoint, Handoff, HarnessContribution
from base.lm.harness.handoff import (
    HANDOFF_VERSION,
    INSTRUCTIONS_FILENAME,
    HandoffSection,
    compaction_reminder,
    instructions_path,
)

DEFAULT_CLUSTER = (ClusterFact("main-mini", "primary host"),)
DEFAULT_ENTRIES = (EntryPoint("meiva.schedules", "run scheduled work"),)


def handoff(
    tmp_path: Path,
    *,
    agent_id: int = 6984,
    instruction: str = "Read hello.txt and reply with the third word.",
    cluster: tuple[ClusterFact, ...] = DEFAULT_CLUSTER,
    entries: tuple[EntryPoint, ...] = DEFAULT_ENTRIES,
) -> Handoff:
    return Handoff(
        agent_id=agent_id,
        instruction=instruction,
        machine="main-mini",
        workspace=tmp_path,
        home=tmp_path / "home",
        label="claude-sdk-bridge",
        cluster=cluster,
        entries=entries,
    )


def test_render_carries_the_six_sections_in_order(tmp_path: Path) -> None:
    text = handoff(tmp_path).render()
    headings = [line for line in text.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Meiva & Your Cluster Identity",
        "## Cluster Machines",
        "## Using the Meiva Python SDK",
        "## Tool & Environment Boundaries",
        "## Collaboration & Reporting",
        "## Standing Instructions",
    ]


def test_render_mentions_identity_and_schedule(tmp_path: Path) -> None:
    text = handoff(tmp_path).render()
    assert "# Role & Operating Context — an agent (claude-sdk-bridge)" in text
    assert "Handoff" not in text
    assert f"- workspace: {tmp_path}" in text
    assert "- machine: main-mini" in text
    assert '"$MEIVA_PYTHON" -c \'' in text
    assert "import meiva" in text
    assert text.rstrip().endswith("Read hello.txt and reply with the third word.")


def test_render_routes_detached_sdk_work_to_a_managed_shell(tmp_path: Path) -> None:
    text = handoff(tmp_path).render()
    assert "`meiva.shell.run_background` from the live session with an explicit timeout" in text
    assert "process ancestry required" in text


def test_size_bytes_matches_the_encoded_render(tmp_path: Path) -> None:
    subject = handoff(tmp_path)
    assert subject.size_bytes() == len(subject.render().encode("utf-8"))


def test_empty_instruction_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="instruction is empty"):
        handoff(tmp_path, instruction="   ")


def test_non_positive_agent_id_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="agent id must be positive"):
        handoff(tmp_path, agent_id=0)


def test_defaults_cover_the_boundary_and_reporting_rules(tmp_path: Path) -> None:
    text = Handoff(
        agent_id=6984,
        instruction="Read hello.txt",
        machine="main-mini",
        workspace=tmp_path,
        home=tmp_path / "home",
    ).render()
    assert "meiva.files" not in text
    assert "meiva.watcher" not in text
    assert "meiva.agents" in text
    assert "meiva.self" in text
    assert "terminate" in text
    assert "Use your native tools for files" in text
    assert "in-turn background commands, monitors, or timers" in text
    assert "prefer `meiva.shell.run_background` and `meiva.schedules`" in text
    assert "`meiva.agents.spawn`" in text
    assert "State what you did and the evidence for it" in text


def test_delegation_guidance_splits_cli_subagents_from_meiva_agents(tmp_path: Path) -> None:
    text = Handoff(
        agent_id=6984,
        instruction="Read hello.txt",
        machine="main-mini",
        workspace=tmp_path,
        home=tmp_path / "home",
    ).render()
    assert "use your CLI's own subagent or task tool" in text
    assert "has no agent id or inbox" in text
    assert "it does not notify you when it finishes" in text
    assert "invisible" not in text


def test_with_contributions_filters_by_harness_and_deduplicates(tmp_path: Path) -> None:
    base = Handoff(
        agent_id=6984,
        instruction="Read hello.txt",
        machine="main-mini",
        workspace=tmp_path,
        home=tmp_path / "home",
    )
    contributions = (
        HarnessContribution(
            harnesses=frozenset({Harness.CODEX, Harness.CLAUDE_CODE}),
            entries=(
                EntryPoint("meiva.schedules", "run scheduled work"),
                EntryPoint("meiva.agents", "duplicate should be ignored"),
            ),
            discipline=("Report progress to your agreed delegator.",),
        ),
        HarnessContribution(
            harnesses=frozenset({Harness.ANTIGRAVITY}),
            entries=(EntryPoint("meiva.agy_only", "antigravity only"),),
        ),
    )
    merged = base.with_contributions(contributions, harness=Harness.CODEX)
    text = merged.render()
    assert "`meiva.schedules` — run scheduled work" in text
    assert "duplicate should be ignored" not in text
    assert "meiva.agy_only" not in text
    assert "Report progress to your agreed delegator." in text


def test_a_contributed_section_is_built_from_the_handoff_and_rendered_before_reporting(
    tmp_path: Path,
) -> None:
    def build(doc: Handoff) -> HandoffSection:
        return HandoffSection("Extra", (f"home is `{doc.home}`",))

    merged = handoff(tmp_path).with_contributions(
        [HarnessContribution(frozenset({Harness.CODEX}), sections=(build,))] * 2,
        harness=Harness.CODEX,
    )
    text = merged.render()
    assert merged.sections == (HandoffSection("Extra", (f"home is `{tmp_path / 'home'}`",)),)
    assert text.index("## Tool & Environment Boundaries") < text.index("## Extra")
    assert text.index("## Extra") < text.index("## Collaboration & Reporting")
    assert f"home is `{tmp_path / 'home'}`" in text


def test_empty_cluster_and_entries_render_placeholders(tmp_path: Path) -> None:
    text = handoff(tmp_path, cluster=(), entries=()).render()
    assert text.count("- (none)") == 2


def test_a_handoff_without_a_saved_file_ends_with_the_instruction(tmp_path: Path) -> None:
    text = handoff(tmp_path).render()
    assert "also saved at" not in text
    assert text.rstrip().endswith("Read hello.txt and reply with the third word.")


def test_the_closing_pointer_names_the_file_and_the_compaction_rule(tmp_path: Path) -> None:
    path = instructions_path(tmp_path)
    doc = handoff(tmp_path)
    text = doc.with_reference_file(path).render()

    assert path.name == INSTRUCTIONS_FILENAME == "meiva_instructions.md"
    assert path.name not in {"CLAUDE.md", "AGENTS.md", "GEMINI.md"}
    assert text.startswith(doc.render().rstrip())
    tail = text.split("## Standing Instructions", 1)[1]
    assert f"`{path}`" in tail
    assert "compacted or summarized" in tail
    assert "before doing anything else" in tail
    assert tail.rstrip().endswith("for the rest of the session.")


def test_contributions_keep_the_saved_file(tmp_path: Path) -> None:
    path = instructions_path(tmp_path)
    merged = (
        handoff(tmp_path)
        .with_reference_file(path)
        .with_contributions(
            [HarnessContribution(frozenset({Harness.CODEX}), overlaps=("extra rule",))],
            harness=Harness.CODEX,
        )
    )
    assert merged.reference_file == path and "extra rule" in merged.overlaps


def test_the_compaction_reminder_names_the_file(tmp_path: Path) -> None:
    path = instructions_path(tmp_path)
    assert f"`{path}`" in compaction_reminder(path)


# meiva:note
# The handoff is a wire format, not an internal dataclass: every provider adapter
# renders the same document and a waking agent reads it as its first message. So
# the field set is pinned here against the version — an adapter that reads
# version 1 must never silently receive a different shape. Add a field, bump
# HANDOFF_VERSION, extend this tuple; anything less fails here first.
# meiva:link base/lm/harness/docs/harness.md
PINNED_HANDOFF_FIELDS = (
    "agent_id",
    "instruction",
    "machine",
    "workspace",
    "home",
    "harness",
    "model",
    "reasoning_effort",
    "label",
    "cluster",
    "entries",
    "overlaps",
    "discipline",
    "sections",
    "reference_file",
)


def test_field_set_is_pinned_to_the_handoff_version() -> None:
    names = tuple(entry.name for entry in fields(Handoff))
    assert HANDOFF_VERSION == 4, (
        "HANDOFF_VERSION moved without PINNED_HANDOFF_FIELDS following it; the "
        "version pins the field set every adapter reads"
    )
    assert names == PINNED_HANDOFF_FIELDS, (
        "Handoff fields changed: bump HANDOFF_VERSION and update "
        "PINNED_HANDOFF_FIELDS in the same commit"
    )


@pytest.mark.parametrize("harness", [Harness.CODEX, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY])
def test_handoff_identity_uses_the_launch_selection(tmp_path: Path, harness: Harness) -> None:
    from base.lm.harness.wiring import handoff_for

    text = handoff_for(
        harness,
        agent_id=7,
        machine="main-mini",
        workspace=tmp_path,
        home=tmp_path,
        model="selected-model",
        reasoning_effort="high",
    ).render()
    assert f"- harness: {harness.value}" in text
    assert "- model: selected-model (reasoning_effort: high)" in text
    assert "meiva agents restart <id> --source agent:<id> --at-turn-end" in text
    assert "submitted from outside your session" not in text
