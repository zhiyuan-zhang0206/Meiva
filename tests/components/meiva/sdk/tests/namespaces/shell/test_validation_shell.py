"""Argument validation of the `meiva.shell` entry points."""

from __future__ import annotations

import pytest

from meiva import shell as _shell

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


class TestShellEntries:
    def test_run_cmd_unwraps(self) -> None:
        stdout, _, _ = _shell.run(("echo sdk-validation-smoke",))  # pyright: ignore[reportArgumentType]
        assert "sdk-validation-smoke" in stdout

    def test_run_multi_element_cmd_type_errors(self) -> None:
        with pytest.raises(TypeError, match="cmd must be a string"):
            _shell.run(("echo a", "echo b"))  # pyright: ignore[reportArgumentType]

    def test_run_background_multi_element_name_type_errors(self) -> None:
        with pytest.raises(TypeError, match="name must be a string"):
            _shell.run_background("echo hi", name=("a", "b"), timeout=60)  # pyright: ignore[reportArgumentType]


class TestShellSessionsNeedTheAgentHost:
    def test_new_without_a_host_connection_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="no agent host connection"):
            _shell.sessions.new("no-host", ttl=60)

    def test_run_background_without_a_host_connection_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="no agent host connection"):
            _shell.run_background("true", name="no-host", timeout=60)

    def test_list_without_a_host_connection_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="no agent host connection"):
            _shell.sessions.list()
