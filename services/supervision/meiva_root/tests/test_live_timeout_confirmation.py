from __future__ import annotations

import pytest

from base.daemon.health import DaemonProbe
from base.native_process.ownership import OwnedProcess
from services.supervision.meiva_root.failure_state import UnitFailureFacts
from services.supervision.meiva_root.health import HealthConfig, HealthMonitor
from services.supervision.meiva_root.probes import ProbeRegistry
from services.supervision.meiva_root.tests.slices import (
    CellProbe,
    FakeClock,
    StubSupervisor,
    clock_over,
)


def _monitor(stub: StubSupervisor, unit_id: str, probe: CellProbe) -> HealthMonitor:
    registry = ProbeRegistry()
    registry.register(unit_id, probe)
    return HealthMonitor(
        stub,
        registry,
        config=HealthConfig(startup_grace_s=0, confirm_live_timeouts=frozenset({"agent-host"})),
        clock=clock_over(FakeClock()),
    )


@pytest.mark.parametrize("interruption", ["alive", "unknown", "reused_pid"])
async def test_only_consecutive_timeouts_on_one_live_generation_trigger_revival(
    interruption: str,
) -> None:
    timeout = DaemonProbe.down("socket timed out", timed_out=True)
    probe = CellProbe(timeout)
    stub = StubSupervisor()
    monitor = _monitor(stub, "agent-host", probe)
    await monitor.run_round()
    assert stub.restart_calls == []
    assert monitor.snapshot()["agent-host"].restart_attempts == 0

    if interruption == "reused_pid":
        stub.generation = (OwnedProcess(42, 101.0, None), 1000.0)
    else:
        probe.verdict = (
            DaemonProbe.up("ok")
            if interruption == "alive"
            else DaemonProbe.unavailable("inspection unavailable")
        )
        await monitor.run_round()
        probe.verdict = timeout

    await monitor.run_round()
    assert stub.restart_calls == []
    await monitor.run_round()
    assert stub.restart_calls == ["agent-host"]


@pytest.mark.parametrize(
    ("unit_id", "absent", "timed_out"),
    [("agent-host", False, False), ("agent-host", True, True), ("other", False, True)],
)
async def test_confirming_live_timeouts_preserves_other_first_round_restarts(
    unit_id: str, absent: bool, timed_out: bool
) -> None:
    stub = StubSupervisor()
    stub.failure_facts = UnitFailureFacts(
        intent_running=True, restart_failed=None, observed_absent=absent
    )
    result = DaemonProbe.down(
        "socket timed out" if timed_out else "connection refused", timed_out=timed_out
    )
    monitor = _monitor(stub, unit_id, CellProbe(result))
    await monitor.run_round()
    assert stub.restart_calls == [unit_id]
