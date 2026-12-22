from __future__ import annotations

from pathlib import Path

import pytest

from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor

_SERVICE = ServiceRef("meiva.test", 501)


def test_process_status_requires_a_pid_exactly_while_running() -> None:
    with pytest.raises(ValueError, match="positive pid"):
        _ = ProcessStatus(ServiceState.RUNNING)
    with pytest.raises(ValueError, match="only a running"):
        _ = ProcessStatus(ServiceState.STOPPED, 12)
    assert ProcessStatus(ServiceState.RUNNING, 12).pid == 12


def test_fake_supervisor_installs_starts_restarts_stops_and_removes(tmp_path: Path) -> None:
    supervisor = FakeProcessSupervisor(first_pid=200)
    unit_path = tmp_path / "test.plist"
    unit = UnitSpec(_SERVICE, unit_path, b"<plist/>")
    supervisor.install(unit)
    assert unit_path.read_bytes() == b"<plist/>"
    assert unit_path.stat().st_mode & 0o777 == 0o600
    assert supervisor.status(_SERVICE).state is ServiceState.NOT_LOADED
    _ = supervisor.reload(_SERVICE, unit_path=unit_path, timeout_s=1.0)
    assert supervisor.status(_SERVICE) == ProcessStatus(ServiceState.RUNNING, 200)

    supervisor.restart(_SERVICE, timeout_s=1.0, unit_path=unit_path)
    assert supervisor.status(_SERVICE) == ProcessStatus(ServiceState.RUNNING, 201)
    supervisor.stop(_SERVICE, timeout_s=1.0)
    assert supervisor.status(_SERVICE).state is ServiceState.NOT_LOADED
    supervisor.remove(_SERVICE, unit_path=unit_path)
    assert not unit_path.exists()
    assert [call.action for call in supervisor.calls] == [
        "install",
        "reload",
        "restart",
        "stop",
        "remove",
    ]
