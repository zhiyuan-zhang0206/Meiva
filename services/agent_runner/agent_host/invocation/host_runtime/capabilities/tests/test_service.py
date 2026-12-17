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
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    ExternalAgentStore,
    ExternalScheduleStore,
    host_db_connection,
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
    assert row["next_launch_at"] == "2026-12-17T12:01:00Z"


async def test_a_named_target_receives_the_message_and_an_unknown_one_is_refused(
    host: CapabilityHost,
) -> None:
    row = await host.service.create_schedule(_every(target=405), creator=CHILD)
    assert (row["target_agent_uuid"], row["target_alias"]) == (str(ROOT), 405)
    with pytest.raises(LookupError, match="Unknown target agent: 999"):
        _ = await host.service.create_schedule(_every(target=999), creator=CHILD)


async def test_a_caller_without_an_agent_identity_must_name_the_target(
    host: CapabilityHost,
) -> None:
    with pytest.raises(ValueError, match="target_agent is required"):
        _ = await host.service.create_schedule(_every(), creator=None)
    row = await host.service.create_schedule(_every(target=407), creator=None)
    assert row["creator_agent_uuid"] is None and row["target_alias"] == 407


async def test_manage_disables_enables_and_runs_now_through_the_routing(
    host: CapabilityHost,
) -> None:
    created = await host.service.create_schedule(_every(), creator=CHILD)
    schedule_id = created["id"]
    assert isinstance(schedule_id, int)
    disabled = await host.service.manage_schedule(schedule_id, "disable")
    assert (disabled["status"], disabled["enabled"], disabled["action"]) == (
        "stopped",
        False,
        "disable",
    )
    enabled = await host.service.manage_schedule(schedule_id, "enable")
    assert enabled["status"] == "scheduled"
    ran = await host.service.manage_schedule(schedule_id, "run_now")
    assert ran["delivery"] == {"delivered": True}
    assert host.agents.sent == [(str(CHILD), "Check CI and report.", str(CHILD))]


async def test_a_failed_run_now_records_its_error_and_raises(host: CapabilityHost) -> None:
    created = await host.service.create_schedule(_every(), creator=CHILD)
    schedule_id = created["id"]
    assert isinstance(schedule_id, int)
    host.agents.refuse = True
    with pytest.raises(RuntimeError, match="unreachable"):
        _ = await host.service.manage_schedule(schedule_id, "run_now")
    with host_db_connection(host.db, read_only=True) as conn:
        rec = ExternalScheduleStore().get_schedule(conn, schedule_id)
    assert rec is not None and rec.last_error == "target host unreachable"


async def test_read_only_and_unknown_schedules_are_refused(host: CapabilityHost) -> None:
    with pytest.raises(PermissionError, match="read-only machine schedule"):
        _ = await host.service.manage_schedule(9001, "disable")
    with pytest.raises(LookupError, match="Unknown schedule_id: 77"):
        _ = await host.service.manage_schedule(77, "disable")


async def test_an_external_agents_label_is_set_and_cleared(host: CapabilityHost) -> None:
    with host_db_connection(host.db) as conn:
        claimed = ExternalAgentStore().claim_identity(
            conn,
            client_name="codex-cli",
            label="worker",
            harness="codex",
            connected_host="mini",
            now="2026-12-17T11:00:00Z",
            allocate_uuid=lambda: "0190a000-0000-7000-8000-000000000999",
        )
    assert (await host.service.set_label(claimed.uuid, "reviewer")).label == "reviewer"
    assert (await host.service.set_label(claimed.uuid, "")).label == ""
    with pytest.raises(LookupError, match="Unknown external agent UUID"):
        _ = await host.service.set_label("0190a000-0000-7000-8000-000000000998", "x")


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
