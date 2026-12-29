"""`HostCapabilityService` against a real host.db: schedules, external labels, memory, ancestors."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.host.agents.agent_roster import RosterAgent
from base.api_contracts.host.agents.ancestor_wire import AncestorLayer, AncestorQuery, AncestorReply
from base.api_contracts.host.capabilities.host_capability_wire import MemorySearchRead, SearchMemory
from mmhr.agent_host.invocation.host_local import inbound_schedule_id
from mmhr.agent_host.invocation.host_runtime.capabilities.callers import (
    AgentCaller,
    ScheduleProcessCaller,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.handlers import (
    search_memory_sdk,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.schedules.decisions import (
    ScheduleSpec,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.service import MemoryAccess
from mmhr.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from mmhr.domain.inbox.host_write import (
    NotCurrentHostError,
)

from .service_fixture import (
    ALIASES,
    CHILD,
    GRANDCHILD,
    REMOTE,
    REMOTE_CHILD,
    ROOT,
    CapabilityHost,
    RecordedDirectory,
    RecordedPeer,
    capability_host,
)

_MACHINE = ScheduleProcessCaller()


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
    await host.service.send_from_schedule(305, "tick", "one", _MACHINE)
    await host.service.send_from_schedule(305, "tick", "one", _MACHINE)
    assert host.sink.sent == [("node", ROOT, "schedule-sdk:one", "tick")] * 2
    await host.service.send_from_schedule(GRANDCHILD, "tick", "two", _MACHINE)
    assert host.sink.sent[-1] == ("node", GRANDCHILD, "schedule-sdk:two", "tick")


async def test_the_script_of_an_agent_sends_as_its_owner_and_names_the_schedule(
    host: CapabilityHost,
) -> None:
    caller = ScheduleProcessCaller(CHILD, f"schedule:{CHILD}:7:2026-12-24T10:00:00Z")
    await host.service.send_from_schedule(305, "tick", "one", caller)
    [(sender, target, key, content)] = host.sink.sent
    assert (sender, target, content) == (str(CHILD), ROOT, "tick")
    assert inbound_schedule_id(key, owner=str(CHILD)) == "7"


async def test_an_agent_creates_a_script_schedule_and_reads_its_script_back(
    host: CapabilityHost,
) -> None:
    spec = _every(message=None, script="print(1)")
    row = await host.service.create_schedule(spec, creator=CHILD)
    assert (row["script"], row["message"], row["target_agent_uuid"]) == ("print(1)", None, None)
    assert await host.service.list_schedules(CHILD) == [row]


async def test_only_an_agent_of_this_host_creates_a_script_schedule(host: CapabilityHost) -> None:
    spec = _every(message=None, script="print(1)")
    with pytest.raises(ValueError, match="only an agent of this host"):
        _ = await host.service.create_schedule(spec, creator=None, external=str(CHILD))
    assert await host.service.list_schedules(None) == []


async def test_a_schedule_send_refuses_unknown_targets_and_a_missing_sink(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        await host.service.send_from_schedule(999, "tick", "one", _MACHINE)
    assert host.sink.sent == []
    unavailable = capability_host(tmp_path / "unavailable", with_sender=False)
    with pytest.raises(NotCurrentHostError, match="cannot deliver schedule messages"):
        await unavailable.service.send_from_schedule(305, "tick", "one", _MACHINE)


def _write_inherit(workspace: Path, body: str) -> Path:
    path = workspace / "memory" / "INHERIT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(f"---\nname: rules\n---\n\n{body}\n", encoding="utf-8")
    return path


def _workspace(tmp_path: Path, agent: UUID) -> Path:
    return tmp_path / "workspaces" / str(agent)


def _query(agent: UUID, *, levels: int = 9, max_body_chars: int = 4000) -> AncestorQuery:
    return AncestorQuery(
        agent=agent, levels=levels, max_body_chars=max_body_chars, sender_host="air"
    )


async def test_ancestor_layers_answer_the_local_chain_with_the_inherit_bodies(
    host: CapabilityHost, tmp_path: Path
) -> None:
    root_path = _write_inherit(_workspace(tmp_path, ROOT), "root rules")
    child_path = _write_inherit(_workspace(tmp_path, CHILD), "child rules")
    grandchild_path = _workspace(tmp_path, GRANDCHILD) / "memory" / "INHERIT.md"

    reply = await host.service.ancestor_layers(_query(GRANDCHILD))
    assert reply == AncestorReply(
        node="mini",
        layers=(
            AncestorLayer(
                uuid=GRANDCHILD,
                alias=ALIASES[GRANDCHILD],
                label=None,
                host="mini",
                inherit_path=str(grandchild_path),
                inherit_body=None,
            ),
            AncestorLayer(
                uuid=CHILD,
                alias=ALIASES[CHILD],
                label=None,
                host="mini",
                inherit_path=str(child_path),
                inherit_body="child rules",
            ),
            AncestorLayer(
                uuid=ROOT,
                alias=ALIASES[ROOT],
                label=None,
                host="mini",
                inherit_path=str(root_path),
                inherit_body="root rules",
            ),
        ),
        next=None,
    )


async def test_a_capped_query_stops_at_the_levels_it_asked_for(
    host: CapabilityHost, tmp_path: Path
) -> None:
    reply = await host.service.ancestor_layers(_query(GRANDCHILD, levels=2))
    assert [layer.uuid for layer in reply.layers] == [GRANDCHILD, CHILD]
    assert reply.next is None


async def test_an_agent_not_on_this_host_has_no_layers(host: CapabilityHost) -> None:
    assert await host.service.ancestor_layers(_query(REMOTE_CHILD)) == AncestorReply(
        node="mini", layers=(), next=None
    )


async def test_a_parent_on_another_host_is_named_as_next(
    host: CapabilityHost, tmp_path: Path
) -> None:
    registry = HostRegistry(
        tmp_path, meiva_home=tmp_path, darwin=False, now=lambda: datetime.now(UTC)
    )
    _ = registry.set_nested_under(CHILD, REMOTE_CHILD)
    reply = await host.service.ancestor_layers(_query(GRANDCHILD))
    assert [layer.uuid for layer in reply.layers] == [GRANDCHILD, CHILD]
    assert reply.next == REMOTE_CHILD


async def test_a_body_is_clipped_one_character_over_the_cap(
    host: CapabilityHost, tmp_path: Path
) -> None:
    _ = _write_inherit(_workspace(tmp_path, CHILD), "x" * 100)
    reply = await host.service.ancestor_layers(_query(GRANDCHILD, max_body_chars=40))
    assert reply.layers[1].inherit_body == "x" * 41


async def test_a_nesting_written_a_moment_ago_counts_without_a_restart(
    host: CapabilityHost, tmp_path: Path
) -> None:
    registry = HostRegistry(
        tmp_path, meiva_home=tmp_path, darwin=False, now=lambda: datetime.now(UTC)
    )
    _ = registry.set_nested_under(CHILD, ROOT)
    reply = await host.service.ancestor_layers(_query(CHILD))
    assert [layer.uuid for layer in reply.layers] == [CHILD, ROOT]


async def test_memory_search_excludes_paths_and_skips_when_unconfigured(
    tmp_path: Path,
) -> None:
    from base.api_contracts.host.capabilities.memory_search import memory_content_hash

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


async def test_a_search_on_demand_that_reaches_its_deadline_has_no_hits(tmp_path: Path) -> None:
    requests: list[str] = []

    async def unreachable(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        _ = await asyncio.Event().wait()
        raise AssertionError(request)

    root = tmp_path / "memory"
    root.mkdir()
    async with httpx.AsyncClient(transport=httpx.MockTransport(unreachable)) as client:
        host = capability_host(
            tmp_path, memory=MemoryAccess(root, "http://mem.local:19531", http_client=client)
        )
        request = SearchMemory(query="shared memory", purpose="search", deadline_seconds=0.02)
        for _ in range(4):
            reply = await search_memory_sdk(host.service, AgentCaller(ROOT), request)
            assert reply == MemorySearchRead(hits=())
    assert requests == ["/v1/search_text"] * 4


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
