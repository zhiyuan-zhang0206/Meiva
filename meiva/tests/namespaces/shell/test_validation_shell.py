"""Argument validation of the `meiva.shell` entry points."""

from __future__ import annotations

from pathlib import Path

import pytest

from meiva import shell as _shell

pytestmark = pytest.mark.usefixtures("sdk_model_owner", "pty_service", "_isolated_agent")


class TestShellEntries:
    def test_run_cmd_unwraps(self) -> None:
        stdout, _, _ = _shell.run(("echo sdk-validation-smoke",))  # pyright: ignore[reportArgumentType]
        assert "sdk-validation-smoke" in stdout

    def test_run_multi_element_cmd_type_errors(self) -> None:
        with pytest.raises(TypeError, match="cmd must be a string"):
            _shell.run(("echo a", "echo b"))  # pyright: ignore[reportArgumentType]

    def test_run_background_normalizes_and_starts(self, _agent_row: int) -> None:
        session_id, output_path = _shell.run_background(
            ("echo hi",),  # pyright: ignore[reportArgumentType]
            name=("bg",),  # pyright: ignore[reportArgumentType]
            keep=True,
            ttl=60,
        )
        try:
            assert Path(output_path).name == f"{session_id}_bg.log"
            assert _shell.sessions.list()[session_id] == "bg"
        finally:
            _shell.sessions.kill(session_id)

    def test_run_background_multi_element_name_type_errors(self) -> None:
        with pytest.raises(TypeError, match="name must be a string"):
            _shell.run_background("echo hi", name=("a", "b"), ttl=60)  # pyright: ignore[reportArgumentType]
