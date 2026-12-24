from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

from base.agents.prompt.profile import display_path
from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.composer.skills import (
    offerable_skills,
    preloaded_skills_text,
)
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import write_skill
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings


def _shown(home: Path, harness: Harness = Harness.CLAUDE_CODE) -> Callable[[Path], str]:
    return partial(display_path, home=home, harness=harness)


def test_a_preloaded_skill_is_delivered_in_full_and_not_offered(tmp_path: Path) -> None:
    for name in ("review", "deploy"):
        write_skill(tmp_path, name)
    prompt = prompt_settings(skills_to_expand_at_start=["review", "absent"]).slices.prompt
    text = preloaded_skills_text(prompt, tmp_path, show=_shown(tmp_path), file_tool="Read")
    assert text is not None
    assert "## meiva.skills.review\n\nPath: ~/skills/review/SKILL.md\n" in text
    assert "# Body of review" in text
    assert "deploy" not in text and "absent" not in text
    offered = {
        candidate.identifier
        for candidate in offerable_skills(prompt, tmp_path, show=_shown(tmp_path))
    }
    assert "deploy" in offered and "review" not in offered


def test_preloaded_skills_keep_their_configured_order_and_skip_an_unreadable_one(
    tmp_path: Path,
) -> None:
    for name in ("first", "second", "gone"):
        write_skill(tmp_path, name)
    body = tmp_path / "skills/gone/SKILL.md"
    body.chmod(0)
    prompt = prompt_settings(skills_to_expand_at_start=["second", "gone", "first"]).slices.prompt
    text = preloaded_skills_text(prompt, tmp_path, show=_shown(tmp_path), file_tool="Read") or ""
    assert text.index("## meiva.skills.second") < text.index("## meiva.skills.first")
    assert "\n\n---\n\n" in text and "gone" not in text
