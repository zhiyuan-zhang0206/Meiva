"""The explicit SDK workspace environment, separate from bare home fixtures."""

from pathlib import Path

import pytest

from base.tests.agent_identity import fixture_workspace
from meiva.tests.fixtures.pin_agent import pin_agent


@pytest.fixture
def workspace(unit_home: Path) -> Path:
    """This test's agent workspace dir (the relative-path base of meiva.files /
    meiva.shell.run / meiva.understand path mode), under the per-test unit home.

    Pins the agent id explicitly instead of relying on the session default context
    (the consumer-local SDK environment) staying unmutated across test
    ordering (a leak through it is exactly what the `_isolated_agent`
    fix in tests/path_scoped/sdk_tests.py guards against).
    """
    pin_agent(1, meiva_home=unit_home)
    return fixture_workspace(1, unit_home)
