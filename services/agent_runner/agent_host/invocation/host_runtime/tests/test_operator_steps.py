"""Operator steps row: the strict route contract and its scope/placement refusals."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from base.cluster.authority.peer_contract.tests.ids import CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_runtime.routes import LocalRoutes
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)

_T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_OTHER = UUID("0190a000-0000-7000-8000-000000000306")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _writes(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    (home / str(_AGENT)).mkdir(parents=True, exist_ok=True)
    writes.activate(_AGENT)
    record_local(writes.node.host_db, writes.node.local_node, _AGENT)
    return writes


def _routes(writes: HostLocalWrites, steps: HostSteps | None) -> LocalRoutes:
    async def no_turn(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not executed")

    return LocalRoutes(
        writes,
        HostTurnExecutor(writes, no_turn, lambda: _T0),
        {_AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal(f"operator:{CLUSTER}"),
        steps=steps,
    )


async def _read_steps(routes: LocalRoutes, agent: UUID = _AGENT) -> tuple[int, bytes, str]:
    handler = routes.build(None)["POST", "/host-local/steps"]
    return await handler(json.dumps({"agent": str(agent)}).encode())


async def test_operator_steps_route_reads_the_steps_snapshot(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: _T0)
    routes = _routes(writes, steps)
    status, raw, _ = await _read_steps(routes)
    assert status == 200
    empty = AgentStepsSnapshot.model_validate_json(raw)
    assert empty.steps == []
    snap = steps.set(
        _AGENT,
        [StepItemIn(title="Inspect", status="in_progress")],
        lambda _conn: None,
        goal="Inspect the change",
    )
    status, raw, _ = await _read_steps(routes)
    assert status == 200
    assert AgentStepsSnapshot.model_validate_json(raw) == snap


async def test_operator_steps_route_refuses_other_agent_and_missing_store(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: _T0)
    routes = _routes(writes, steps)
    status, _, _ = await routes.apply_operator(
        "steps",
        _AGENT,
        json.dumps({"agent": str(_OTHER)}).encode(),
        lambda _state: None,
    )
    assert status == 400
    missing_status, _, _ = await _read_steps(_routes(writes, None))
    assert missing_status == 404
