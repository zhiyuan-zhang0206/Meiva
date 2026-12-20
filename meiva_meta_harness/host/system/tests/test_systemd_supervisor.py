from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    UnitSpec,
)
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor

_SERVICE = ServiceRef("io.meiva.test", 501)
_MESSAGE = "systemd supervision is not implemented yet"
_PORT_METHODS = tuple(
    name
    for name, _ in inspect.getmembers(ProcessSupervisor, inspect.isfunction)
    if not name.startswith("_")
)


def _invoke(supervisor: SystemdSupervisor, method: str, tmp_path: Path) -> None:
    unit = UnitSpec(_SERVICE, tmp_path / "unit", b"unit")
    match method:
        case "install":
            supervisor.install(unit, start=True, replace_loaded=False)
        case "start":
            supervisor.start(_SERVICE, unit_path=unit.path)
        case "stop":
            supervisor.stop(_SERVICE, timeout_s=1.0)
        case "restart":
            supervisor.restart(_SERVICE, timeout_s=1.0, unit_path=unit.path)
        case "reload":
            _ = supervisor.reload(_SERVICE, unit_path=unit.path, timeout_s=1.0)
        case "status":
            _ = supervisor.status(_SERVICE)
        case "remove":
            supervisor.remove(_SERVICE, unit_path=unit.path)
        case _:
            pytest.fail(f"add port method {method!r} to SystemdSupervisor and this test")


@pytest.mark.parametrize("method", _PORT_METHODS)
def test_systemd_supervisor_raises_for_every_port_method(method: str, tmp_path: Path) -> None:
    supervisor = SystemdSupervisor()
    with pytest.raises(NotImplementedError) as raised:
        _invoke(supervisor, method, tmp_path)
    assert str(raised.value) == _MESSAGE
