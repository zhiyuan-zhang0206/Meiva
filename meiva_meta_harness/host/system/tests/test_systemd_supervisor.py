from __future__ import annotations

import pytest

from meiva_meta_harness.host.system.process_supervisor import (
    ServiceRef,
)
from meiva_meta_harness.host.system.systemd_supervisor import (
    SYSTEMD_NOT_IMPLEMENTED,
    SystemdSupervisor,
)

_SERVICE = ServiceRef("meiva.test", 501)


def test_systemd_supervisor_raises_instead_of_pretending_to_work() -> None:
    supervisor = SystemdSupervisor()
    with pytest.raises(NotImplementedError) as raised:
        _ = supervisor.status(_SERVICE)
    assert str(raised.value) == SYSTEMD_NOT_IMPLEMENTED
