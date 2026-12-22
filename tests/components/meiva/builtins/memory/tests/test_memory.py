# meiva:note
# `meiva.memory.SHARED_PATH` + `PERSONAL_PATH` + `search` unit tests. The SDK asks the host that
# runs the agent over its SDK socket and never imports the embedder or a vector store; the
# host side is tested in `host_runtime/capabilities/tests`. This file only tests the SDK-host
# wire and the SHARED_PATH prefix conversion.

import json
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
from base.api_contracts.host.host_capability_wire import MemoryHit, MemorySearchRead, SearchMemory
from base.paths import meiva_home
from meiva.sdk_surface import install, process_context
from meiva.sdk_surface.installation import NO_SURFACE
from meiva.support.host_sdk import CallerIdentity, HostSDKRefusal, HostSDKRequest, IdentifyCaller
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.support.tests.host_sdk.host_sdk_stub import host_sdk_stub

# ── Install the SDK surface (meiva.memory is a framework namespace) ───────────────


@pytest.fixture(autouse=True)
def _install_memory_sdk() -> Iterator[None]:
    install.install(
        NO_SURFACE,
        sampling=fixed_sampling_owner(),
    )
    yield
    install.uninstall()


# meiva:note
# An agent builds absolute note paths as `SHARED_PATH / "xxx.md"`, so the constant is an absolute
# `pathlib.Path` and not a string.
def test_path_is_absolute() -> None:
    assert meiva.memory.SHARED_PATH.is_absolute()


def test_path_under_unit_home() -> None:
    # meiva:note
    # Shared notes are rooted beneath the unit's Vault checkout.
    assert meiva_home() / "vault" / "memory" == meiva.memory.SHARED_PATH


def test_path_is_path_object() -> None:
    assert isinstance(meiva.memory.SHARED_PATH, Path)


# ── PERSONAL_PATH constant ───────────────────────────────────────────────


def test_personal_path_is_the_memory_folder_of_the_agent_workspace() -> None:
    from base.paths import workspace_dir
    from meiva.tests.fixtures.pin_agent import pin_agent

    pin_agent(17)
    assert workspace_dir(17, home=meiva_home()) / "memory" == meiva.memory.PERSONAL_PATH
    assert isinstance(meiva.memory.PERSONAL_PATH, Path)
    assert "PERSONAL_PATH" in meiva.memory.__all_for_meiva__


def test_personal_path_needs_an_agent_identity() -> None:
    from meiva.tests.fixtures.pin_agent import pin_no_identity

    pin_no_identity()
    with pytest.raises(AttributeError, match="needs an established agent identity"):
        _ = meiva.memory.PERSONAL_PATH
    assert not hasattr(meiva.memory, "PERSONAL_PATH")


def test_there_is_no_memory_writer() -> None:
    """Notes are written with `meiva.files`; `meiva.memory` has no `write`."""
    assert "write" not in meiva.memory.__all_for_meiva__
    assert not hasattr(meiva.memory, "write")


@pytest.mark.parametrize("name", ["SHARED_PATH", "PERSONAL_PATH"])
def test_path_docs_explain_file_access_without_a_note_template(name: str) -> None:
    from meiva.tests.fixtures.pin_agent import pin_agent

    pin_agent(17)
    doc = {"SHARED_PATH": meiva.memory.SHARED_PATH, "PERSONAL_PATH": meiva.memory.PERSONAL_PATH}[
        name
    ].__doc__
    assert doc is not None
    assert f"meiva.files.write(meiva.memory.{name}" in doc
    assert "MEMORY.md" in doc
    for template_detail in (
        "# <Title>",
        "How to apply",
        "frontmatter",
        "8000",
        "one line per note",
    ):
        assert template_detail not in doc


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


def test_search_default_k_is_5(search_wire: _SearchWire) -> None:
    """`k` default = 5."""
    meiva.memory.search("q")
    [request] = search_wire.requests
    assert isinstance(request, SearchMemory) and request.k == 5


def test_search_defaults_timeout_to_none(search_wire: _SearchWire) -> None:
    """No `timeout` leaves the host deadline unspecified on the wire."""
    meiva.memory.search("q")
    [request] = search_wire.requests
    assert isinstance(request, SearchMemory) and request.deadline_seconds is None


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


def test_search_prefixes_paths_with_memory_path(search_wire: _SearchWire) -> None:
    """Pool-relative paths become absolute paths in this machine's memory pool."""
    search_wire.results.extend(
        [
            MemoryHit(path="notes/foo.md", description="desc1", tags=(), score=0.9, chunk="foo"),
            MemoryHit(path="bar.md", description="", tags=(), score=0.4, chunk="bar passage"),
        ]
    )
    results = meiva.memory.search("any")
    assert [m.path for m in results] == [
        meiva.memory.SHARED_PATH / "notes" / "foo.md",
        meiva.memory.SHARED_PATH / "bar.md",
    ]
    assert all(m.path.is_absolute() for m in results)


def test_search_empty_result(search_wire: _SearchWire) -> None:
    """The host returns no hit → SDK also returns []."""
    assert meiva.memory.search("nothing matches") == []


def test_path_exported_in_all() -> None:
    assert "SHARED_PATH" in meiva.memory.__all_for_meiva__


def test_search_exported_in_all() -> None:
    assert "search" in meiva.memory.__all_for_meiva__


def test_search_detailed_removed() -> None:
    assert "search_detailed" not in meiva.memory.__all_for_meiva__
    assert not hasattr(meiva.memory, "search_detailed")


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


def test_memory_match_is_exported_for_help() -> None:
    """The result type is on the agent surface so `help(meiva.memory)` renders its fields."""
    assert "MemoryMatch" in meiva.memory.__all_for_meiva__
    assert meiva.memory.MemoryMatch._fields == ("path", "description", "tags", "score", "chunk")


def test_search_empty_result_desc(search_wire: _SearchWire) -> None:
    """No matches returns empty list."""
    assert meiva.memory.search("nothing") == []


def test_search_default_k_desc(search_wire: _SearchWire) -> None:
    """Default k=5."""
    meiva.memory.search("q")
    [request] = search_wire.requests
    assert isinstance(request, SearchMemory) and request.k == 5


# meiva:note
# Runs child_face_boundary.py in a clean subprocess via trusted sys.executable to verify that
# importing the memory SDK module pulls in no decision stack, agent runtime, or new httpx.
def test_the_subprocess_face_imports_no_decision_stack_agent_runtime_or_new_http_client() -> None:
    from . import child_face_boundary

    child = subprocess.run(  # noqa: S603
        [sys.executable, child_face_boundary.__file__],
        check=True,
        capture_output=True,
        text=True,
    )
    boundary = json.loads(child.stdout)
    assert boundary["imported"][1:] == ["meiva.memory"]
    assert boundary["absolute"] == []
    assert boundary["added_httpx"] == []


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


def test_a_host_launched_process_without_a_home_has_no_shared_pool() -> None:
    with host_sdk_stub(lambda _request: HostSDKRefusal(reason="invalid_request")) as stub:
        outcomes = _bare_child(stub.environ)
    assert outcomes["shared"] == {
        "error": "AttributeError",
        "message": "meiva.memory.SHARED_PATH needs a bound context or a host-launched process",
    }
