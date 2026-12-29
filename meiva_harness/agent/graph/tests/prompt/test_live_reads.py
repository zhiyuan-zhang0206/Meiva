# meiva:note
# The readers in `meiva_harness/agent/graph/prompt/live.py` are the one place the prompt builder looks at the
# live `meiva` SDK; these tests run them against a per-test unit home with real skill folders,
# a real install registry and a real machine `mcp.json`.
from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.paths import skills_dir
from meiva.sdk_surface.context.process.tests.context_home import (
    context_over_unit_home as context_over_unit_home,
)
from meiva.support.packages.skills.tests.homes import start_without_builtins
from meiva_harness.agent.graph.tests.prompt.skill_support import write_skill
from meiva_harness.input_composer.prompt.live import (
    read_mcp_servers,
    read_skills,
)


def _skills_under(home: Path) -> list[str]:
    return [skill["name"] for skill in read_skills((), home=home, user_home=home)]


def _install_skill(home: Path, name: str) -> None:
    write_skill(skills_dir(home), name, name, f"{name} desc")


def test_every_skill_folder_is_read_and_staging_residue_is_not(unit_home: Path) -> None:
    _ = start_without_builtins(unit_home)
    _install_skill(unit_home, "alpha")
    write_skill(skills_dir(unit_home), ".stray.new", "stray", "staging residue")

    assert _skills_under(unit_home) == ["alpha"]


# meiva:note
# A server's `description` that is not a string stops the read and names the server, as `meiva.mcps` does.
def test_a_server_description_that_is_not_a_string_names_the_server(unit_home: Path) -> None:
    config = {"mcpServers": {"alpha": {"command": "alpha-server", "description": 7}}}
    (unit_home / "mcp.json").write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(TypeError, match="alpha: description must be a string, got int"):
        read_mcp_servers((), home=unit_home)


# meiva:note
# The skill and MCP readers look under the home they are handed, not the process's own.
def test_the_readers_look_under_the_home_they_are_handed(unit_home: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-home"
    _ = start_without_builtins(unit_home)
    _ = start_without_builtins(other)
    write_skill(skills_dir(other), "alpha", "alpha", "alpha desc")
    (other / "mcp.json").write_text(
        json.dumps({"mcpServers": {"fs": {"command": "x", "description": "files"}}}),
        encoding="utf-8",
    )

    assert _skills_under(other) == ["alpha"]
    assert _skills_under(unit_home) == []
    handed = {m.name: m.description for m in read_mcp_servers((), home=other)}
    assert handed["fs"] == "files"
    assert "fs" not in {m.name for m in read_mcp_servers((), home=unit_home)}


def test_read_skills_includes_only_the_given_workspace_and_overrides_global(
    unit_home: Path, tmp_path: Path
) -> None:
    _ = start_without_builtins(unit_home)
    _install_skill(unit_home, "alpha")
    ws_a, ws_b, ws_missing = tmp_path / "ws-a", tmp_path / "ws-b", tmp_path / "ws-missing"
    write_skill(skills_dir(ws_a), "alpha", "alpha", "ws-a override")
    write_skill(skills_dir(ws_a), "beta", "beta", "only a")
    write_skill(skills_dir(ws_b), "gamma", "gamma", "only b")

    skills_a = {
        s["name"]: s["description"]
        for s in read_skills((), home=unit_home, user_home=tmp_path, workspace=ws_a)
    }
    skills_b = {
        s["name"]: s["description"]
        for s in read_skills((), home=unit_home, user_home=tmp_path, workspace=ws_b)
    }
    skills_missing = {
        s["name"]: s["description"]
        for s in read_skills((), home=unit_home, user_home=tmp_path, workspace=ws_missing)
    }
    assert skills_a == {"alpha": "ws-a override", "beta": "only a"}
    assert skills_b == {"alpha": "alpha desc", "gamma": "only b"}
    assert skills_missing == {"alpha": "alpha desc"}
