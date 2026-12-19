"""Peer reads on `HostCapabilityService`: status, last message and machine snapshots."""

from __future__ import annotations

from pathlib import Path

import pytest

from base.api_contracts.live_chat import AttachedRunStatus
from base.api_contracts.peer_capability import AgentMessageRow, AgentStatusRow
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.peer import (
    read_peer_status as read_peer_status_snapshot,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    AgentCaller,
    ExternalCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    host_db_connection,
    upsert_local_agent_summary,
)

from .service_fixture import (
    CHILD,
    GRANDCHILD,
    ROOT,
    RecordedCalls,
    RecordedPeer,
    RecordedPeerStatus,
    capability_host,
)


async def test_local_status_prefers_attached_and_falls_back_to_running(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    assert (await host.service.read_peer_status(405, ExternalCaller(None))).status == "idling"
    host.peer.running[ROOT] = 1
    assert (await host.service.read_peer_status(405, ExternalCaller(None))).status == "running"
    host.peer.attached[ROOT] = "idle"
    row = await host.service.read_peer_status(str(ROOT), ExternalCaller(None))
    assert row == AgentStatusRow(uuid=str(ROOT), alias=405, label=None, status="idling")
    host.peer.attached[ROOT] = "unavailable"
    assert (await host.service.read_peer_status(405, ExternalCaller(None))).status == "unavailable"


async def test_remote_status_uses_node_calls_or_reports_unavailable(tmp_path: Path) -> None:
    calls = RecordedCalls(status="running")
    host = capability_host(tmp_path / "remote", peer=RecordedPeer(calls=calls))
    row = await host.service.read_peer_status(407, ExternalCaller(None))
    assert row == AgentStatusRow(uuid=str(GRANDCHILD), alias=407, label=None, status="running")
    assert calls.requests[0][0] is None
    assert calls.requests[0][1] == GRANDCHILD

    caller = AgentCaller(ROOT, lambda _grant: True, lambda: None, lambda _conn: None)
    _ = await host.service.read_peer_status(407, caller)
    assert calls.requests[1][0] == ROOT

    no_route = capability_host(tmp_path / "no-route")
    assert (
        await no_route.service.read_peer_status(407, ExternalCaller(None))
    ).status == "unavailable"

    failed = capability_host(
        tmp_path / "failed", peer=RecordedPeer(calls=RecordedCalls(status=ValueError("bad")))
    )
    assert (
        await failed.service.read_peer_status(407, ExternalCaller(None))
    ).status == "unavailable"

    denied = capability_host(
        tmp_path / "denied", peer=RecordedPeer(calls=RecordedCalls(status=PermissionError("no")))
    )
    with pytest.raises(PermissionError):
        _ = await denied.service.read_peer_status(407, ExternalCaller(None))


async def test_unknown_status_fails_fast_and_unknown_or_ambiguous_targets_are_refused(
    tmp_path: Path,
) -> None:
    async def bogus_attached(_agent: object) -> AttachedRunStatus | None:
        return "bogus"  # type: ignore[return-value]

    with pytest.raises(ValueError, match="Unknown attached run status"):
        _ = await read_peer_status_snapshot(
            cluster_uuid=ROOT,
            host_node="mini",
            local_node="mini",
            read_running=lambda _agent: None,
            read_attached=bogus_attached,
            agent_calls=None,
        )

    host = capability_host(tmp_path)
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await host.service.read_peer_status(999, ExternalCaller(None))
    host.agents.ambiguous.add(405)
    with pytest.raises(ValueError, match="ambiguous"):
        _ = await host.service.read_peer_status(405, ExternalCaller(None))


async def test_last_message_reads_local_replies_and_remote_peers(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    host.peer.turns.replies[ROOT] = None
    assert (await host.service.read_peer_message(405, ExternalCaller(None))) == AgentMessageRow(
        uuid=str(ROOT), alias=405, label=None, text=None
    )
    host.peer.turns.replies[CHILD] = "local reply"
    assert (await host.service.read_peer_message(406, ExternalCaller(None))) == AgentMessageRow(
        uuid=str(CHILD), alias=406, label=None, text="local reply"
    )

    calls = RecordedCalls(last_message="remote reply")
    remote = capability_host(tmp_path / "remote", peer=RecordedPeer(calls=calls))
    row = await remote.service.read_peer_message(407, ExternalCaller(None))
    assert row == AgentMessageRow(uuid=str(GRANDCHILD), alias=407, label=None, text="remote reply")
    assert calls.requests[0][0] is None

    missing = capability_host(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="Cannot read remote last message on air"):
        _ = await missing.service.read_peer_message(407, ExternalCaller(None))
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await missing.service.read_peer_message(999, ExternalCaller(None))


async def test_machines_report_local_and_remote_status_and_harnesses(tmp_path: Path) -> None:
    status = RecordedPeerStatus(endpoints=frozenset({"air"}), states={"air": "responding"})
    host = capability_host(
        tmp_path / "observed",
        peer=RecordedPeer(
            peer_status=status,
            available_harnesses=("meiva", "codex"),
        ),
    )
    with host_db_connection(host.db) as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                agent_id=500,
                agent_uuid=str(GRANDCHILD),
                host="air",
                updated_at="2026-12-17T12:00:00Z",
                harness="antigravity",
            ),
        )
    rows = await host.service.list_machines()
    assert rows == [
        {
            "name": "air",
            "status": "online",
            "local": False,
            "harnesses": ["antigravity"],
        },
        {
            "name": "mini",
            "status": "online",
            "local": True,
            "harnesses": ["meiva", "codex"],
        },
    ]

    status.states["air"] = "unavailable"
    assert (await host.service.list_machines())[0]["status"] == "offline"
    status.states["air"] = "unverified"
    assert (await host.service.list_machines())[0]["status"] == "unknown"

    cursor_host = capability_host(tmp_path / "cursor")
    with host_db_connection(cursor_host.db) as conn:
        _ = conn.execute(
            "INSERT INTO peer_sync_cursors (peer_host, last_seq, observed_at, reachable) "
            "VALUES ('air', 3, '2026-12-17T12:00:00Z', 1)"
        )
    assert (await cursor_host.service.list_machines())[0]["status"] == "online"
    with host_db_connection(cursor_host.db) as conn:
        _ = conn.execute("UPDATE peer_sync_cursors SET reachable = 0 WHERE peer_host = 'air'")
    assert (await cursor_host.service.list_machines())[0]["status"] == "offline"
