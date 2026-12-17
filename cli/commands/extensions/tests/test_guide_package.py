from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

import meiva.skills
from cli.commands.extensions.skills_sync import converge_skills
from cli.commands.extensions.tests.support.source_bindings import PROD_ELSEWHERE
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home

REPO = Path(__file__).resolve().parents[4]
GUIDE = REPO / "meiva_builtins" / "skills" / "platform" / "meiva-guide"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for name in ("meiva-guide",):
        shutil.copytree(
            REPO / "meiva_builtins" / "skills" / "platform" / name,
            repo / "meiva_builtins" / "skills" / "platform" / name,
        )
    shutil.copytree(
        REPO / "meiva_builtins" / "skills" / "practice" / "meiva-workflow",
        repo / "meiva_builtins" / "skills" / "practice" / "meiva-workflow",
    )
    return repo


def test_converged_namespaces_load_real_task_instructions(tmp_path: Path, unit_home: Path) -> None:
    repo = _repo(tmp_path)
    converge_skills(repo, unit_home, PROD_ELSEWHERE)

    root_body = (Path(meiva.skills.meiva_guide.path) / "SKILL.md").read_text(encoding="utf-8")
    assert "meiva agents send" in root_body

    guide = meiva.skills.meiva_guide
    expected = (
        (guide.agents, "Switching Harnesses"),
        (guide.deploy, "Deploy, update and roll back"),
        (guide.operations, "Alert review"),
        (guide.modification_layers, "L4"),
        (guide.packages.install, "Find candidates"),
        (guide.schedules, "One round per wake"),
        (guide.external_agents, "External Harness Agents"),
        (meiva.skills.meiva_workflow.capability_timescale, "Gather evidence"),
    )
    for skill, instruction in expected:
        body = (Path(skill.path) / "SKILL.md").read_text(encoding="utf-8")
        assert instruction in body

    for read in (
        lambda: meiva.skills.meiva_package_installer,
        lambda: meiva.skills.meiva_schedule_writer,
        lambda: meiva.skills.meiva_use_other_agents,
        lambda: meiva.skills.meiva_ui,
        lambda: meiva.skills.meiva_watcher,
        lambda: meiva.skills.meiva_ultra_speed,
    ):
        with pytest.raises(AttributeError):
            read()


def _assert_portable_reading_links(target: Path) -> None:
    for document in target.rglob("*.md"):
        prose = re.sub(r"```.*?```|`[^`]*`", "", document.read_text(), flags=re.DOTALL)
        for link in re.findall(r"\]\(([^)]+)\)", prose):
            if "://" in link or link.startswith("#"):
                continue
            destination = (document.parent / link.split("#")[0]).resolve()
            assert destination.is_relative_to(target)
            assert destination.is_file()


def test_guide_markdown_passes_skill_scanner_without_critical_findings() -> None:
    from base.packages.skills.scan import criticals, scan_file

    for document in sorted(GUIDE.rglob("*.md")):
        raw = document.read_bytes()
        rel = document.relative_to(GUIDE).as_posix()
        assert criticals(scan_file(rel, len(raw), raw)) == []


def test_guide_reading_links_stay_inside_the_skill() -> None:
    # External harnesses receive the guide as one copied directory, so every reading link must
    # resolve inside it.
    _assert_portable_reading_links(GUIDE)
