"""The SDK-installation guard (`tests/fixtures/plugin_registrations.py`) sees what an SDK load installs and drops all of it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_GATE_CHILD = Path(__file__).with_name("child_gate_without_agent_layer.py")


def test_a_surface_installed_without_the_agent_layer_is_seen() -> None:
    """A plugin load that never imports `meiva_harness.agent.state` (the schedule runner's in-process script)
    still installs namespaces and members on the SDK surface. The gate must see them, or the
    fixture never drops them and they stay for the rest of the worker. A fresh interpreter
    guarantees the agent layer is absent."""
    result = subprocess.run(  # noqa: S603 - fixed interpreter and child script
        [sys.executable, str(_GATE_CHILD)], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr


def test_an_sdk_load_leaves_no_installation_behind(request: pytest.FixtureRequest) -> None:
    """A real `load_extensions()` leaves its installation in the xdist worker, and a later partial
    cleanup then saw a half-installed surface.

    The autouse `_restore_plugin_registrations` (`tests/fixtures/plugin_registrations.py`) closes
    that: it is wired onto every test, it sees a real `load_extensions()`, and its reset removes
    the installation.
    """
    from meiva.sdk_surface.context.installation.state import installed
    from meiva.sdk_surface.lifecycle.extensions import load_extensions
    from tests.fixtures.plugin_registrations import (
        drop_plugin_registrations,
        plugin_registrations_present,
    )

    assert "_restore_plugin_registrations" in request.fixturenames
    assert not plugin_registrations_present()

    load_extensions()
    assert plugin_registrations_present()
    assert installed() is not None

    drop_plugin_registrations()  # the guard's action, made observable
    assert not plugin_registrations_present()
    assert installed() is None
