"""The names each core `meiva` namespace shows to the agent do not change by accident.

`help()`, SDK-expand and the call-counting wrappers all read the same list
(`agent_visible_names`). A helper that moves between modules, or a submodule that gains a
public name, must not widen what an agent sees. These literals are the surface as reviewed; a
deliberate change to a namespace edits its list here in the same PR.
"""

from __future__ import annotations

import pytest

import meiva
from meiva.sdk_surface.discovery import agent_visible_names
from meiva_harness.lm.tests.packages.builtin_skills import builtin_top_level

_SURFACE: dict[str, list[str]] = {
    "agents": [
        "AgentDirectoryPage",
        "AgentRow",
        "SpawnedAgent",
        "get_last_message",
        "get_status",
        "interrupt",
        "list_agents",
        "send_message",
        "spawn",
    ],
    "self": [
        "AGENT_ID",
        "ALIAS",
        "MACHINE_SPEC",
        "MachineSpec",
        "attach",
        "claim_alias",
        "compact",
        "restart",
        "timeline",
    ],
    "schedules": [
        "Schedule",
        "at",
        "cancel",
        "cron",
        "disable",
        "enable",
        "every",
        "get",
        "list",
        "run_now",
    ],
    "ui": ["ask", "close_question", "set_steps"],
    "web": ["SearchResult", "fetch", "search"],
    # The skill tree is data: a unit home with no user skills shows the code tree's built-ins.
    "skills": builtin_top_level(),
    "files": ["append", "delete", "edit", "glob", "read", "workspace", "write"],
    "cwd": ["get", "set"],
    "shell": ["run", "run_background", "sessions"],
    "memory": ["SHARED_PATH", "PERSONAL_PATH", "MemoryMatch", "search"],
}

_TOP_LEVEL = [
    "agents",
    "cwd",
    "files",
    "help",
    "mcps",
    "memory",
    "schedules",
    "self",
    "shell",
    "skills",
    "ui",
    "understand",
    "web",
]


@pytest.mark.parametrize("namespace", sorted(_SURFACE))
def test_the_agent_visible_names_of_a_core_namespace_are_pinned(namespace: str) -> None:
    module = {
        "agents": meiva.agents,
        "schedules": meiva.schedules,
        "self": meiva.self,
        "ui": meiva.ui,
        "web": meiva.web,
        "skills": meiva.skills,
        "files": meiva.files,
        "cwd": meiva.cwd,
        "shell": meiva.shell,
        "memory": meiva.memory,
    }[namespace]
    assert agent_visible_names(module) == _SURFACE[namespace]


def test_agent_relationship_queries_are_absent_from_sdk() -> None:
    assert not hasattr(meiva.agents, "Neighbor")
    assert not hasattr(meiva.agents, "get_ancestors")
    assert not hasattr(meiva.agents, "get_neighbors")


def test_agent_resource_release_and_legacy_controls_are_absent_from_sdk() -> None:
    assert not hasattr(meiva.agents, "restart")
    assert not hasattr(meiva.agents, "RestartResult")
    assert not hasattr(meiva.agents, "hide")
    assert not hasattr(meiva.agents, "unhide")
    assert not hasattr(meiva.self, "terminate")
    assert not hasattr(meiva.self, "release")
    assert not hasattr(meiva.agents, "terminate")
    assert not hasattr(meiva.agents, "resurrect")
    assert not hasattr(meiva.agents, "release")
    assert not hasattr(meiva.agents, "TerminateOutcome")


def test_the_top_level_namespaces_are_pinned() -> None:
    assert agent_visible_names(meiva) == _TOP_LEVEL


# meiva:note
# `meiva.context` stays importable for framework code, but `meiva.help()` does not
# list it or the connections it carries.
def test_the_connection_and_context_names_are_not_shown_to_the_agent() -> None:
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        meiva.help()
    shown = buf.getvalue()
    for name in ("context", "DB", "REDIS"):
        assert f"meiva.{name}" not in shown
    assert "context.sql" not in shown


# meiva:note
# The servers come from the machine's mcp.json and the plugins' bundled .mcp.json, so the list is live; what is pinned is that nothing else is in it (no `servers` / `description` helper: `meiva.help(meiva.mcps)` is the listing).
def test_the_mcps_surface_is_the_configured_servers_alone() -> None:
    from meiva import mcps

    assert set(agent_visible_names(mcps)) == set(dir(mcps))
