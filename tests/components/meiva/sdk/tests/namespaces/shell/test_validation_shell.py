"""Argument validation of the `meiva.shell` entry points."""

from __future__ import annotations

import pytest

from meiva import shell as _shell

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


class TestShellSessionsNeedTheAgentHost:
    def test_run_background_without_a_host_connection_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="no agent host connection"):
            _shell.run_background("true", name="no-host", timeout=60)
