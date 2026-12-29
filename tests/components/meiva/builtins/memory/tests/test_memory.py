# meiva:note
# `meiva.memory.SHARED_PATH` + `PERSONAL_PATH` + `search` unit tests. The SDK asks the host that
# runs the agent over its SDK socket and never imports the embedder or a vector store; the
# host side is tested in `host_runtime/capabilities/tests`. This file only tests the SDK-host
# wire and the SHARED_PATH prefix conversion.

import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import pytest
from pydantic import TypeAdapter

import meiva
from base.api_contracts.host.capabilities.host_capability_wire import (
    MemoryHit,
    MemorySearchRead,
    SearchMemory,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    CallerIdentity,
    HostSDKRefusal,
    HostSDKRequest,
    IdentifyCaller,
)
from base.daemon.tests.host_sdk_stub import host_sdk_stub
from base.paths import meiva_home
from meiva.sdk_surface.context.installation.state import NO_SURFACE
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.lifecycle import install

# ── Install the SDK surface (meiva.memory is a framework namespace) ───────────────


@pytest.fixture(autouse=True)
def _install_memory_sdk() -> Iterator[None]:
    install.install(
        NO_SURFACE,
    )
    yield
    install.uninstall()


def test_path_under_unit_home() -> None:
    # meiva:note
    # Shared notes are rooted beneath the unit's Vault checkout.
    assert meiva_home() / "vault" / "memory" == meiva.memory.SHARED_PATH


# ── PERSONAL_PATH constant ───────────────────────────────────────────────


def test_personal_path_is_the_memory_folder_of_the_agent_workspace() -> None:
    from meiva.support.context.tests.agents import fixture_workspace
    from meiva.tests.fixtures.pin_agent import pin_agent

    pin_agent(17)
    assert fixture_workspace(17) / "memory" == meiva.memory.PERSONAL_PATH
    assert isinstance(meiva.memory.PERSONAL_PATH, Path)
    assert "PERSONAL_PATH" in meiva.memory.__all_for_meiva__


# ── search SDK layer (host SDK socket) ───────────────────────────────────


class _SearchWire(NamedTuple):
    requests: list[HostSDKRequest]
    results: list[MemoryHit]


@pytest.fixture
def search_wire() -> Iterator[_SearchWire]:
    results: list[MemoryHit] = []

    def answer(request: HostSDKRequest) -> MemorySearchRead:
        assert isinstance(request, SearchMemory)
        return MemorySearchRead(hits=tuple(results))

    with host_sdk_stub(answer) as stub:
        bound = process_context.current_context()
        process_context.bind_context(replace(bound, environ=stub.environ))
        try:
            yield _SearchWire(stub.requests, results)
        finally:
            process_context.bind_context(bound)


def test_search_forwards_query_and_k_to_the_host(search_wire: _SearchWire) -> None:
    """The SDK sends the query and result limit as one host memory-search request."""
    meiva.memory.search("test query", k=7)
    [request] = search_wire.requests
    assert request == SearchMemory(query="test query", k=7, purpose="search")


def test_search_forwards_timeout(search_wire: _SearchWire) -> None:
    """A caller-provided `timeout` reaches the host unmodified as the search deadline."""
    meiva.memory.search("q", timeout=7)
    [request] = search_wire.requests
    assert isinstance(request, SearchMemory) and request.deadline_seconds == 7.0


def test_search_rejects_non_number_timeout(search_wire: _SearchWire) -> None:
    """A non-numeric `timeout` fails at the SDK boundary before any host request."""
    from meiva.memory import search_unwrapped as sdk_search

    with pytest.raises(TypeError, match="timeout must be"):
        sdk_search("q", timeout="fast")  # type: ignore[arg-type]
    assert search_wire.requests == []


# -- search returns MemoryMatch tuples --


def test_search_returns_named_matches(search_wire: _SearchWire) -> None:
    """Each match carries the absolute path, description, tags, score and chunk, in order."""
    search_wire.results.extend(
        [
            MemoryHit(
                path="notes/project.md",
                description="Project note",
                tags=("type/project", "x"),
                score=0.82,
                chunk="the passage",
            ),
            MemoryHit(path="bar.md", description="", tags=(), score=0.3, chunk="other"),
        ]
    )
    results = meiva.memory.search("project")
    assert results == [
        meiva.memory.MemoryMatch(
            meiva.memory.SHARED_PATH / "notes" / "project.md",
            "Project note",
            ["type/project", "x"],
            0.82,
            "the passage",
        ),
        meiva.memory.MemoryMatch(meiva.memory.SHARED_PATH / "bar.md", "", [], 0.3, "other"),
    ]
    first = results[0]
    assert (first.path, first.description, first.tags, first.score, first.chunk) == tuple(first)
    assert isinstance(first.tags, list)


# ── a bare host-launched process (an external harness's CodeAct subprocess) ──

_CHILD_CALLS = Path(__file__).with_name("child_memory_calls.py")
_OUTCOMES = TypeAdapter(dict[str, dict[str, str]])
_AGENT = UUID("01900000-0000-7000-8000-000000000017")


def _bare_child(environ: dict[str, str]) -> dict[str, dict[str, str]]:
    done = subprocess.run(  # noqa: S603 — the test's own interpreter and script
        [sys.executable, str(_CHILD_CALLS)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
        env={"PATH": os.defpath, **environ},
    )
    return _OUTCOMES.validate_json(done.stdout)


# meiva:note
# The child binds no context; its environment carries only what a host gives a launched harness:
# the SDK socket and `MEIVA_HOME`. The paths come from those two, and search reaches the host.
def test_a_bare_host_launched_process_reads_both_paths_and_searches(tmp_path: Path) -> None:
    home, workspace = tmp_path / "home", tmp_path / "workspace"

    def answer(request: HostSDKRequest) -> CallerIdentity | MemorySearchRead | HostSDKRefusal:
        if isinstance(request, IdentifyCaller):
            return CallerIdentity(agent=_AGENT, workspace=workspace)
        if isinstance(request, SearchMemory):
            return MemorySearchRead(
                hits=(
                    MemoryHit(path="notes/foo.md", description="", tags=(), score=0.9, chunk="x"),
                )
            )
        return HostSDKRefusal(reason="invalid_request")

    with host_sdk_stub(answer) as stub:
        outcomes = _bare_child({**stub.environ, "MEIVA_HOME": str(home)})
    pool = home / "vault" / "memory"
    assert outcomes == {
        "shared": {"value": str(pool)},
        "personal": {"value": str(workspace / "memory")},
        "search": {"value": str([str(pool / "notes" / "foo.md")])},
    }
    assert [r.query for r in stub.requests if isinstance(r, SearchMemory)] == ["merge"]


# meiva:note
# Outside a host the same reads refuse: a `MEIVA_HOME` alone (a developer shell) names no host
# pool, and with no socket there is no identity and no search.
def test_a_bare_process_outside_a_host_is_refused(tmp_path: Path) -> None:
    outcomes = _bare_child({"MEIVA_HOME": str(tmp_path)})
    assert outcomes["shared"] == {
        "error": "AttributeError",
        "message": "meiva.memory.SHARED_PATH needs a bound context or a host-launched process",
    }
    assert outcomes["personal"] == {
        "error": "AttributeError",
        "message": "meiva.memory.PERSONAL_PATH needs an established agent identity",
    }
    assert outcomes["search"] == {
        "error": "RuntimeError",
        "message": "meiva.memory.search requires an active node host SDK socket",
    }
