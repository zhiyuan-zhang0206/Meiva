# meiva:note
# Shared fixtures for the CLI tests (registered by `tests/fixtures/path_scopes.py`).
#
# Production service and OS job boundaries remain guarded by the root fixtures.

from __future__ import annotations

import pytest

from base.cluster.tests.machine_identity import as_machine as as_machine
from meiva_meta_harness.cli.commands.tests.health_port_guard import (
    guard_health_port_gate as guard_health_port_gate,
)
from meiva_meta_harness.cli.database.tests.cli_tests import (
    installed_machine_identity as installed_machine_identity,
)
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime
from meiva_meta_harness.pty_sessions.tests.client.pty_reaper import pty_reaper as pty_reaper


@pytest.fixture(autouse=True)
def _cli_orchestration_guards(
    guard_health_port_gate: None,
    homes_get_their_own_ports: None,
) -> None:
    """Protect the same CLI effects as the package-local CLI test owner."""
