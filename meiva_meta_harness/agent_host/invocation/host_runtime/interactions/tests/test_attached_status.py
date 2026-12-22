from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.external_bridge.wire import (
    BridgeBinding,
    BridgePayload,
    BridgeStatus,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import (
    record_hosted,
    set_runner,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_BINDING = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="selected-cascade",
)
_STAMP = datetime(2026, 12, 20, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(root: Path) -> HostLocalWrites:
    home = root / "node"
    agents_dir = home / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True)
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            home / "host.db",
            CLUSTER,
            frozenset({"mini"}),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


def _project(writes: HostLocalWrites, payload: BridgePayload) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, _BINDING, [payload])


async def test_attached_status_reader_uses_only_the_current_projection(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    binding: BridgeBinding | None = None

    def active(_agent: UUID) -> BridgeBinding | None:
        return binding

    reader = AttachedRunStatusReader(writes, active)
    assert await reader.read_if_attached(AGENT) is None
    set_runner(writes.node.host_db, AGENT, Runner.BRIDGE)
    assert await reader.read_if_attached(AGENT) == "unavailable"
    _project(writes, BridgeStatus(status="running"))
    binding = _BINDING
    assert await reader.read_if_attached(AGENT) == "running"

    binding = None
    assert await reader.read_if_attached(AGENT) == "unavailable"
