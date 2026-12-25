from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

from base.agents.prompt.profile import display_path
from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.composer.skills import (
    indexed_skills,
    offerable_skills,
    preloaded_skills_text,
)
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import write_skill
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings


def _shown(home: Path, harness: Harness = Harness.CLAUDE_CODE) -> Callable[[Path], str]:
    return partial(display_path, home=home, harness=harness)


def _write_workspace_skill(
    workspace: Path, name: str, *, description: str | None = None, body: str | None = None
) -> None:
    folder = workspace / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    desc = f"Workspace playbook {name}" if description is None else description
    text = f"# Workspace body of {name}" if body is None else body
    _ = (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n{text}\n",
        encoding="utf-8",
    )


def test_a_preloaded_skill_is_delivered_in_full_and_not_offered(tmp_path: Path) -> None:
    for name in ("review", "deploy"):
        write_skill(tmp_path, name)
    workspace = tmp_path / "ws"
    prompt = prompt_settings(skills_to_expand_at_start=["review", "absent"]).slices.prompt
    text = preloaded_skills_text(
        prompt, tmp_path, workspace=workspace, show=_shown(tmp_path), file_tool="Read"
    )
    assert text is not None
    assert "## meiva.skills.review\n\nPath: ~/skills/review/SKILL.md\n" in text
    assert "# Body of review" in text
    assert "deploy" not in text and "absent" not in text
    offered = {
        candidate.identifier
        for candidate in offerable_skills(
            prompt, tmp_path, workspace=workspace, show=_shown(tmp_path)
        )
    }
    assert "deploy" in offered and "review" not in offered


def test_preloaded_skills_keep_their_configured_order_and_skip_an_unreadable_one(
    tmp_path: Path,
) -> None:
    for name in ("first", "second", "gone"):
        write_skill(tmp_path, name)
    body = tmp_path / "skills/gone/SKILL.md"
    body.chmod(0)
    workspace = tmp_path / "ws"
    prompt = prompt_settings(skills_to_expand_at_start=["second", "gone", "first"]).slices.prompt
    text = (
        preloaded_skills_text(
            prompt, tmp_path, workspace=workspace, show=_shown(tmp_path), file_tool="Read"
        )
        or ""
    )
    assert text.index("## meiva.skills.second") < text.index("## meiva.skills.first")
    assert "\n\n---\n\n" in text and "gone" not in text


def test_workspace_skills_are_isolated_per_agent_and_tolerate_missing_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_skill(home, "shared")
    ws_a, ws_b, ws_empty = tmp_path / "ws-a", tmp_path / "ws-b", tmp_path / "ws-empty"
    _write_workspace_skill(ws_a, "only-a")
    _write_workspace_skill(ws_b, "only-b")
    prompt = prompt_settings(skills_to_expand_at_start=["only-a"]).slices.prompt
    show = _shown(tmp_path)

    assert indexed_skills(prompt, home, workspace=ws_a, show=show) == {"only-a", "shared"}
    assert indexed_skills(prompt, home, workspace=ws_b, show=show) == {"only-b", "shared"}
    assert indexed_skills(prompt, home, workspace=ws_empty, show=show) == {"shared"}
    assert {c.identifier for c in offerable_skills(prompt, home, workspace=ws_a, show=show)} == {
        "shared"
    }
    assert {c.identifier for c in offerable_skills(prompt, home, workspace=ws_b, show=show)} == {
        "only-b",
        "shared",
    }
    text_a = preloaded_skills_text(prompt, home, workspace=ws_a, show=show, file_tool="Read") or ""
    text_b = preloaded_skills_text(prompt, home, workspace=ws_b, show=show, file_tool="Read") or ""
    assert "## meiva.skills.only_a\n\nPath: ~/ws-a/skills/only-a/SKILL.md\n" in text_a
    assert "# Workspace body of only-a" in text_a
    assert "only-a" not in text_b


def test_workspace_skill_overrides_global_in_preload_and_recall(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_skill(home, "shared")
    ws_a, ws_b = tmp_path / "ws-a", tmp_path / "ws-b"
    _write_workspace_skill(ws_a, "shared", description="Override from ws-a", body="# ws-a body")
    show = _shown(tmp_path)

    preload_prompt = prompt_settings(skills_to_expand_at_start=["shared"]).slices.prompt
    text_a = (
        preloaded_skills_text(preload_prompt, home, workspace=ws_a, show=show, file_tool="Read")
        or ""
    )
    text_b = (
        preloaded_skills_text(preload_prompt, home, workspace=ws_b, show=show, file_tool="Read")
        or ""
    )
    assert "# ws-a body" in text_a and "# Body of shared" not in text_a
    assert "# Body of shared" in text_b

    recall_prompt = prompt_settings().slices.prompt
    recall_a = {
        c.identifier: c.description
        for c in offerable_skills(recall_prompt, home, workspace=ws_a, show=show)
    }
    recall_b = {
        c.identifier: c.description
        for c in offerable_skills(recall_prompt, home, workspace=ws_b, show=show)
    }
    assert recall_a["shared"] == "Override from ws-a"
    assert recall_b["shared"] == "Fixture playbook shared"
