from __future__ import annotations

import re
from pathlib import Path

import pytest

import meiva.skills
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home

REPO = Path(__file__).resolve().parents[5]
GUIDE = REPO / "meiva_builtins" / "skills" / "platform" / "meiva-guide"


def test_builtin_namespaces_load_real_task_instructions() -> None:
    root_body = (Path(meiva.skills.meiva_guide.path) / "SKILL.md").read_text(encoding="utf-8")
    assert "meiva agents send" in root_body

    guide = meiva.skills.meiva_guide
    expected = (
        (guide.agents, "Switching Harnesses"),
        (guide.deploy, "Deploy and update"),
        (guide.operations, "Alert review"),
        (guide.modification_layers, "L4"),
        (guide.packages.install, "Find candidates"),
        (guide.schedules, "One round per wake"),
        (guide.external_agents, "External Harness Agents"),
        (guide.external_bridge, "Connecting and Collaborating as a Bridged or External MCP Agent"),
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
    from meiva.support.packages.skills.scan import criticals, scan_file

    for document in sorted(GUIDE.rglob("*.md")):
        raw = document.read_bytes()
        rel = document.relative_to(GUIDE).as_posix()
        assert criticals(scan_file(rel, len(raw), raw)) == []


def test_guide_reading_links_stay_inside_the_skill() -> None:
    # External harnesses receive the guide as one copied directory, so every reading link must
    # resolve inside it.
    _assert_portable_reading_links(GUIDE)
