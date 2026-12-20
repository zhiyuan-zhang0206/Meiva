# meiva:note
# The readers in `meiva_harness/agent/graph/prompt/live.py` are the one place the prompt builder looks at the
# live `meiva` SDK; these tests run them against a per-test unit home with real skill folders,
# a real install registry and a real machine `mcp.json`.
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from base.agents.prompt.capabilities import McpServer
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, skills_dir
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home
from meiva_harness.agent.graph.tests.prompt.skill_support import write_skill
from meiva_harness.input_composer.prompt.live import (
    read_mcp_servers,
    read_skills,
    read_view,
    skill_view,
)
from meiva_harness.lm.tests.packages.builtin_skills import installed_names

ENVIRON = dict(os.environ)

pytestmark = pytest.mark.usefixtures("unit_home")


def _install_skill(name: str) -> None:
    write_skill(skills_dir(meiva_home()), name, name, f"{name} desc")


def test_every_skill_folder_is_read_and_staging_residue_is_not() -> None:
    _install_skill("alpha")
    write_skill(skills_dir(meiva_home()), ".stray.new", "stray", "staging residue")

    assert installed_names(read_skills((), home=meiva_home(), environ=ENVIRON)) == ["alpha"]


def test_a_disabled_skills_surface_is_not_read() -> None:
    _install_skill("alpha")

    assert read_skills(("skills",), home=meiva_home(), environ=ENVIRON) == ()


def test_a_view_with_no_configured_lists_does_not_scan() -> None:
    _install_skill("alpha")

    view = read_view((), (), (), home=meiva_home(), environ=ENVIRON)

    assert view.skills == ()


def test_the_view_carries_the_configured_lists_and_the_catalog() -> None:
    _install_skill("alpha")

    view = read_view(("*",), ("alpha",), ("watcher",), home=meiva_home(), environ=ENVIRON)

    assert (view.inject, view.expand) == (("*",), ("alpha",))
    assert "watcher" in view.disabled
    assert installed_names(view.skills) == ["alpha"]


def test_unresolved_inject_names_warn_each_time_the_view_is_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_skill("alpha")
    prompt = fixture_slices(
        {"skills_to_inject_into_system_prompt": ["alpha", "ghost"]}, default_reader=defaults()
    ).prompt

    with caplog.at_level("WARNING", logger="meiva_harness.input_composer.prompt.live"):
        skill_view(prompt, home=meiva_home(), environ=ENVIRON)
        skill_view(prompt, home=meiva_home(), environ=ENVIRON)

    assert caplog.text.count("skills_to_inject_into_system_prompt: skill 'ghost' not found") == 2


def test_a_disabled_mcps_surface_is_not_read() -> None:
    assert read_mcp_servers(("mcps",), home=meiva_home()) == ()


def test_configured_servers_are_read_with_their_descriptions() -> None:
    config = {"mcpServers": {"alpha": {"command": "alpha-server", "description": "Alpha server"}}}
    (meiva_home() / "mcp.json").write_text(json.dumps(config), encoding="utf-8")

    assert McpServer("alpha", "Alpha server") in read_mcp_servers((), home=meiva_home())


# meiva:note
# A server's `description` that is not a string stops the read and names the server, as `meiva.mcps` does.
def test_a_server_description_that_is_not_a_string_names_the_server() -> None:
    config = {"mcpServers": {"alpha": {"command": "alpha-server", "description": 7}}}
    (meiva_home() / "mcp.json").write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(TypeError, match="alpha: description must be a string, got int"):
        read_mcp_servers((), home=meiva_home())


# meiva:note
# The skill and MCP readers look under the home they are handed, not the process's own.
def test_the_readers_look_under_the_home_they_are_handed(tmp_path: Path) -> None:
    other = tmp_path / "other-home"
    write_skill(skills_dir(other), "alpha", "alpha", "alpha desc")
    (other / "mcp.json").write_text(
        json.dumps({"mcpServers": {"fs": {"command": "x", "description": "files"}}}),
        encoding="utf-8",
    )

    assert installed_names(read_skills((), home=other, environ=ENVIRON)) == ["alpha"]
    assert installed_names(read_skills((), home=meiva_home(), environ=ENVIRON)) == []
    handed = {m.name: m.description for m in read_mcp_servers((), home=other)}
    assert handed["fs"] == "files"
    assert "fs" not in {m.name for m in read_mcp_servers((), home=meiva_home())}
