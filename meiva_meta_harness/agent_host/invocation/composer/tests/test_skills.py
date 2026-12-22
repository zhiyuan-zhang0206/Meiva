from __future__ import annotations

from pathlib import Path

from meiva_meta_harness.agent_host.invocation.composer.skills import (
    offerable_skills,
    preloaded_skills_text,
)
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import write_skill
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings


def test_a_preloaded_skill_is_delivered_in_full_and_not_offered(tmp_path: Path) -> None:
    for name in ("review", "deploy"):
        write_skill(tmp_path, name)
    prompt = prompt_settings(skills_to_expand_at_start=["review", "absent"]).slices.prompt
    text = preloaded_skills_text(prompt, tmp_path, file_tool="Read")
    assert text is not None
    assert "## meiva.skills.review" in text and "# Body of review" in text
    assert "deploy" not in text and "absent" not in text
    offered = {candidate.identifier for candidate in offerable_skills(prompt, tmp_path)}
    assert "deploy" in offered and "review" not in offered


def test_no_preloaded_skills_means_no_note(tmp_path: Path) -> None:
    write_skill(tmp_path, "review")
    prompt = prompt_settings(skills_to_expand_at_start=[]).slices.prompt
    assert preloaded_skills_text(prompt, tmp_path, file_tool="Read") is None
