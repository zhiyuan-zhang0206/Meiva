"""`HostCapabilityService` against a real host.db: schedules, external labels, memory, birth chain."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from base.agents.incarnation.host_capability_wire import BornAncestor
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    MemoryAccess,
)

from .service_fixture import CHILD, GRANDCHILD, ROOT, CapabilityHost, capability_host


@pytest.fixture
def host(tmp_path: Path) -> Iterator[CapabilityHost]:
    yield capability_host(tmp_path)


def _every(**changes: object) -> ScheduleSpec:
    fields: dict[str, object] = {
        "name": "check-ci",
        "trigger_kind": "every",
        "message": "Check CI and report.",
        "interval_seconds": 60,
    }
    fields.update(changes)
    return ScheduleSpec(**fields)  # pyright: ignore[reportArgumentType]


async def test_a_schedule_an_agent_creates_targets_and_is_owned_by_that_agent(
    host: CapabilityHost,
) -> None:
    row = await host.service.create_schedule(_every(), creator=CHILD)
    assert row["creator_agent_uuid"] == str(CHILD)
    assert row["creator_alias"] == 406
    assert row["target_agent_uuid"] == str(CHILD)
    assert row["target_alias"] == 406
    assert row["machine"] == "mini"
    assert row["status"] == "scheduled"
    assert row["source"] == "local_agent"
    assert row["next_launch_at"] == "2026-12-17T12:01:00Z"
    assert await host.service.list_schedules(ROOT) == []
    assert [r["id"] for r in await host.service.list_schedules(CHILD)] == [row["id"]]


async def test_a_named_target_receives_the_message_and_an_unknown_one_is_refused(
    host: CapabilityHost,
) -> None:
    row = await host.service.create_schedule(_every(target=405), creator=CHILD)
    assert (row["target_agent_uuid"], row["target_alias"]) == (str(ROOT), 405)
    with pytest.raises(LookupError, match="Unknown target agent: 999"):
        _ = await host.service.create_schedule(_every(target=999), creator=CHILD)


async def test_a_caller_without_an_agent_identity_creates_a_node_schedule(
    host: CapabilityHost,
) -> None:
    with pytest.raises(ValueError, match="target_agent is required"):
        _ = await host.service.create_schedule(_every(), creator=None)
    row = await host.service.create_schedule(_every(target=406), creator=None, external="x")
    assert row["creator_agent_uuid"] is None and row["target_alias"] == 406
    assert row["source"] == "machine"
    assert [r["id"] for r in await host.service.list_schedules(None)] == [row["id"]]
    remote = await host.service.create_schedule(_every(target=407), creator=None)
    assert remote["target_alias"] == 407


async def test_manage_disables_enables_and_runs_now_through_the_engine(
    host: CapabilityHost,
) -> None:
    created = await host.service.create_schedule(_every(), creator=CHILD)
    schedule_id = created["id"]
    assert isinstance(schedule_id, int)
    disabled = await host.service.manage_schedule(schedule_id, "disable", caller=CHILD)
    assert (disabled["status"], disabled["enabled"], disabled["action"]) == (
        "stopped",
        False,
        "disable",
    )
    enabled = await host.service.manage_schedule(schedule_id, "enable", caller=CHILD)
    assert enabled["status"] == "scheduled"
    ran = await host.service.manage_schedule(schedule_id, "run_now", caller=CHILD)
    assert ran["action"] == "run_now"
    assert [(sent[0], sent[1], sent[3]) for sent in host.sink.sent] == [
        (str(CHILD), CHILD, "Check CI and report.")
    ]


async def test_cancel_removes_the_schedule_and_unknown_ones_are_refused(
    host: CapabilityHost,
) -> None:
    created = await host.service.create_schedule(_every(), creator=CHILD)
    schedule_id = created["id"]
    assert isinstance(schedule_id, int)
    cancelled = await host.service.manage_schedule(schedule_id, "cancel", caller=CHILD)
    assert (cancelled["status"], cancelled["enabled"]) == ("cancelled", False)
    assert await host.service.list_schedules(CHILD) == []
    with pytest.raises(LookupError):
        _ = await host.service.get_schedule(schedule_id, CHILD)
    with pytest.raises(ValueError, match="enable, disable, cancel or run_now"):
        _ = await host.service.manage_schedule(schedule_id, "pause", caller=CHILD)


def test_the_birth_chain_walks_recorded_parents_nearest_first(host: CapabilityHost) -> None:
    assert host.service.born_chain(GRANDCHILD) == (
        BornAncestor(agent_id=406, label="lead", machine="mini", depth=1),
        BornAncestor(agent_id=405, label=None, machine="mini", depth=2),
    )
    assert host.service.born_chain(ROOT) == ()


async def test_memory_search_excludes_paths_and_recall_needs_the_semantic_index(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    root.mkdir()
    for name in ("alpha", "beta"):
        _ = (root / f"{name}.md").write_text(f"# {name}\nshared memory note\n", encoding="utf-8")
    host = capability_host(tmp_path, memory=MemoryAccess(root))
    rows = await host.service.memory_search("shared memory", k=5, exclude=frozenset({"beta.md"}))
    assert [row["path"] for row in rows] == ["alpha.md"]
    assert await host.service.memory_search("shared memory", k=5, purpose="recall") == []


async def test_memory_search_asks_the_sidecar_text_search_before_scanning(tmp_path: Path) -> None:
    root = tmp_path / "memory"
    root.mkdir()
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        hit = {"path": "notes/alpha.md", "score": 0.9, "snippet": "Cluster parity"}
        return httpx.Response(200, json={"results": [hit]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        access = MemoryAccess(root, "http://mem.local:8290", http_client=client)
        host = capability_host(tmp_path, memory=access)
        rows = await host.service.memory_search("parity", k=3)
    assert [row["score"] for row in rows] == [0.9]
    assert str(asked[0].url) == "http://mem.local:8290/search"


async def test_memory_read_returns_one_note_and_refuses_escaping_paths(tmp_path: Path) -> None:
    root = tmp_path / "memory"
    (root / "notes").mkdir(parents=True)
    note = root / "notes" / "alpha.md"
    _ = note.write_text("# Alpha\nread me\n", encoding="utf-8")
    outside = tmp_path / "secret.md"
    _ = outside.write_text("secret\n", encoding="utf-8")
    (root / "escape.md").symlink_to(outside)
    host = capability_host(tmp_path, memory=MemoryAccess(root))

    row = await host.service.memory_read(" notes/alpha.md ")
    assert row == {
        "path": "notes/alpha.md",
        "content": "# Alpha\nread me\n",
        "size_bytes": len(b"# Alpha\nread me\n"),
    }
    with pytest.raises(LookupError, match="Memory note not found"):
        _ = await host.service.memory_read("notes/missing.md")
    with pytest.raises(ValueError, match="relative path"):
        _ = await host.service.memory_read("/etc/passwd")
    with pytest.raises(ValueError, match="traverse outside"):
        _ = await host.service.memory_read("notes/../secret.md")
    with pytest.raises(PermissionError, match="symlinked"):
        _ = await host.service.memory_read("escape.md")
    unconfigured = capability_host(tmp_path / "other")
    with pytest.raises(LookupError, match="not configured"):
        _ = await unconfigured.service.memory_read("notes/alpha.md")
