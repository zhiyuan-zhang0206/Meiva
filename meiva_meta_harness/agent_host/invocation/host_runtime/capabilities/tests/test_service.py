"""`HostCapabilityService` against a real host.db: schedules, external labels, memory, birth chain."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.host.host_capability_wire import BornAncestor
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.service import MemoryAccess
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
)

from .service_fixture import (
    CHILD,
    GRANDCHILD,
    REMOTE,
    ROOT,
    CapabilityHost,
    RecordedDirectory,
    RecordedPeer,
    capability_host,
)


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
    assert row["creator_alias"] == 306
    assert row["target_agent_uuid"] == str(CHILD)
    assert row["target_alias"] == 306
    assert row["machine"] == "mini"
    assert row["status"] == "scheduled"
    assert row["source"] == "local_agent"
    assert row["next_launch_at"] == "2026-12-17T12:01:00Z"
    assert await host.service.list_schedules(ROOT) == []
    assert [r["id"] for r in await host.service.list_schedules(CHILD)] == [row["id"]]


async def test_a_named_target_receives_the_message_and_an_unknown_one_is_refused(
    host: CapabilityHost,
) -> None:
    row = await host.service.create_schedule(_every(target=305), creator=CHILD)
    assert (row["target_agent_uuid"], row["target_alias"]) == (str(ROOT), 305)
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await host.service.create_schedule(_every(target=999), creator=CHILD)


async def test_a_target_named_by_uuid_needs_no_alias(tmp_path: Path) -> None:
    unnamed = RosterAgent(
        agent=REMOTE,
        node="air",
        alias=None,
        label=None,
        harness="meiva",
        display_to_user=False,
        last_active_at=None,
    )
    host = capability_host(tmp_path, peer=RecordedPeer(directory=RecordedDirectory((unnamed,))))
    for target in (REMOTE, str(REMOTE)):
        row = await host.service.create_schedule(_every(target=target), creator=CHILD)
        assert (row["target_agent_uuid"], row["target_alias"]) == (str(REMOTE), None)


async def test_a_caller_without_an_agent_identity_creates_a_node_schedule(
    host: CapabilityHost,
) -> None:
    with pytest.raises(ValueError, match="target_agent is required"):
        _ = await host.service.create_schedule(_every(), creator=None)
    caller = "0190a000-0000-7000-8000-000000000999"
    row = await host.service.create_schedule(_every(target=306), creator=None, external=caller)
    assert row["creator_agent_uuid"] == caller and row["target_alias"] == 306
    assert row["source"] == "machine"
    assert [r["id"] for r in await host.service.list_schedules(None)] == [row["id"]]
    remote = await host.service.create_schedule(_every(target=307), creator=None)
    assert remote["target_alias"] == 307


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


async def test_a_schedule_send_is_keyed_by_the_clients_operation_key(
    host: CapabilityHost,
) -> None:
    await host.service.send_from_schedule(305, "tick", "one")
    await host.service.send_from_schedule(305, "tick", "one")
    assert host.sink.sent == [("node", ROOT, "schedule-sdk:one", "tick")] * 2
    await host.service.send_from_schedule(GRANDCHILD, "tick", "two")
    assert host.sink.sent[-1] == ("node", GRANDCHILD, "schedule-sdk:two", "tick")


async def test_a_schedule_send_refuses_unknown_targets_and_a_missing_sink(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        await host.service.send_from_schedule(999, "tick", "one")
    assert host.sink.sent == []
    unavailable = capability_host(tmp_path / "unavailable", with_sender=False)
    with pytest.raises(NotCurrentHostError, match="cannot deliver schedule messages"):
        await unavailable.service.send_from_schedule(305, "tick", "one")


def test_the_birth_chain_walks_recorded_parents_nearest_first(host: CapabilityHost) -> None:
    assert host.service.born_chain(GRANDCHILD) == (
        BornAncestor(uuid=CHILD, alias=306, label="lead", host="mini", depth=1),
        BornAncestor(uuid=ROOT, alias=305, label=None, host="mini", depth=2),
    )
    assert host.service.born_chain(ROOT) == ()


async def test_memory_search_excludes_paths_and_skips_when_unconfigured(
    tmp_path: Path,
) -> None:
    from base.api_contracts.memory_search import memory_content_hash

    root = tmp_path / "memory"
    root.mkdir()
    texts = {name: f"# {name}\nshared memory note\n" for name in ("alpha", "beta")}
    for name, body in texts.items():
        _ = (root / f"{name}.md").write_text(body, encoding="utf-8")
    unconfigured = capability_host(tmp_path, memory=MemoryAccess(root))
    assert await unconfigured.service.memory_search("shared memory", k=5) == []
    assert await unconfigured.service.memory_search("shared memory", k=5, purpose="recall") == []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search_text":
            assert json.loads(request.content)["exclude"] == ["beta.md"]
            hits = [
                {
                    "path": "alpha.md",
                    "content_hash": memory_content_hash(texts["alpha"]),
                    "kind": "body",
                    "chunk_idx": 0,
                    "score": 0.85,
                }
            ]
            return httpx.Response(200, json={"hits": hits, "embedding_space": "fp"})
        assert request.url.path == "/v1/rerank"
        return httpx.Response(
            200,
            json={"hits": [{"path": "alpha.md", "score": 0.91, "cosine": 0.85}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        host = capability_host(
            tmp_path,
            memory=MemoryAccess(root, "http://mem.local:19531", http_client=client),
        )
        rows = await host.service.memory_search(
            "shared memory", k=5, exclude=frozenset({"beta.md"})
        )
    assert [row["path"] for row in rows] == ["alpha.md"]


async def test_memory_search_runs_two_stage_search_text_and_rerank(tmp_path: Path) -> None:
    from base.api_contracts.memory_search import memory_content_hash

    root = tmp_path / "memory"
    (root / "notes").mkdir(parents=True)
    body = "# Parity\nCluster parity note\n"
    _ = (root / "notes" / "alpha.md").write_text(body, encoding="utf-8")
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if request.url.path == "/v1/search_text":
            hit = {
                "path": "notes/alpha.md",
                "content_hash": memory_content_hash(body),
                "kind": "body",
                "chunk_idx": 0,
                "score": 0.9,
            }
            return httpx.Response(200, json={"hits": [hit], "embedding_space": "fp"})
        assert request.url.path == "/v1/rerank"
        return httpx.Response(
            200,
            json={"hits": [{"path": "notes/alpha.md", "score": 0.82, "cosine": 0.9}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        access = MemoryAccess(root, "http://mem.local:19531", http_client=client)
        host = capability_host(tmp_path, memory=access)
        rows = await host.service.memory_search("parity", k=3)
    assert [row["score"] for row in rows] == [0.82]
    assert [row["cosine"] for row in rows] == [0.9]
    assert [str(req.url) for req in asked] == [
        "http://mem.local:19531/v1/search_text",
        "http://mem.local:19531/v1/rerank",
    ]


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
