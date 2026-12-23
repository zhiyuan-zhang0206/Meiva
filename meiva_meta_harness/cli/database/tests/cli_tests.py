# meiva:note
# Shared fixtures for the CLI tests (registered by `tests/fixtures/path_scopes.py`).
#
# Production service and OS job boundaries remain guarded by `meiva_meta_harness/cli/conftest.py`
# and the root fixtures.

from __future__ import annotations

import pytest

from base.api_contracts.machine_identity import MachineIdentityReader
from base.cluster.tests.machine_identity import as_machine as as_machine
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime
from meiva_meta_harness.pty_sessions.tests.client.pty_reaper import pty_reaper as pty_reaper


@pytest.fixture
def installed_machine_identity(command_runtime: CommandRuntime) -> MachineIdentityReader:
    """Give this case's explicit owner the provenance of an installed unit."""
    command_runtime.host_identity.set(name="unit-test-machine")
    return command_runtime.host_identity
