# meiva:note
# Shared fixtures for the CLI tests (registered by `tests/fixtures/path_scopes.py`).
#
# Production service and OS job boundaries remain guarded by `cli/conftest.py`
# and the root fixtures.

from __future__ import annotations

import pytest

from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import as_machine as as_machine
from base.sessions.pty.tests.pty_reaper import pty_reaper as pty_reaper
from cli.database.runtime import CommandRuntime
from cli.database.tests.command_inputs import command_runtime as command_runtime


@pytest.fixture
def installed_machine_identity(command_runtime: CommandRuntime) -> MachineIdentityReader:
    """Give this case's explicit owner the provenance of an installed unit."""
    command_runtime.machine.set(name="unit-test-machine")
    return command_runtime.machine
