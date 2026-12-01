# meiva:note
# `meiva.shell.run_background`: the SDK entry's argument checks and its wiring to the agent's workspace, session and log.  The line a run executes, its log ring and the end-to-end behaviour of a run (notice, close, failures) are the implementation's, tested in `meiva/shell/tests` against a real pty-sessions service with a recording CLI. Here the entry runs with the real `meiva` CLI beside the interpreter.
import contextlib
import shlex
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import meiva
from base.paths import meiva_home, workspace_dir

pytestmark = [
    pytest.mark.usefixtures("sdk_model_owner", "pty_service", "_isolated_agent"),
]


def test_run_background_rejects_empty_cmd() -> None:
    with pytest.raises(ValueError, match="cmd cannot be empty"):
        meiva.shell.run_background("   ", name="test-empty", timeout=120)


def test_run_background_rejects_unknown_notify() -> None:
    with pytest.raises(ValueError, match="notify must be one of"):
        meiva.shell.run_background("echo hi", name="test-notify", timeout=120, notify="success")


def test_run_background_requires_name() -> None:
    with pytest.raises(TypeError):
        meiva.shell.run_background("echo hi")  # type: ignore[call-arg]


def test_run_background_rejects_removed_keep_and_ttl_kwargs() -> None:
    fn: Any = meiva.shell.run_background
    with pytest.raises(TypeError):
        fn("echo hi", name="test-keep", timeout=60, keep=True)
    with pytest.raises(TypeError):
        fn("echo hi", name="test-ttl", ttl=60)


@pytest.mark.flaky
def test_run_background_runs_in_the_workspace_and_logs_there(_agent_row: int) -> None:
    command = shlex.join([sys.executable, str(Path(__file__).with_name("background_sdk_probe.py"))])
    session_id, output_path = meiva.shell.run_background(
        f"{command} && pwd", name="test-facade", timeout=120
    )
    try:
        workspace = workspace_dir(_agent_row, home=meiva_home())
        log_path = Path(output_path)
        assert log_path == workspace / ".shell_logs" / f"{session_id}_test-facade.log"
        deadline = time.monotonic() + 15
        log = ""
        while time.monotonic() < deadline and "[exit 0]" not in log:
            time.sleep(0.1)
            log = log_path.read_text()
        assert f"facade-owner: {_agent_row}" in log, log
        assert str(workspace.resolve()) in log or str(workspace) in log, log
        assert log.strip().endswith("[exit 0]"), log
        close_deadline = time.monotonic() + 10
        while time.monotonic() < close_deadline and session_id in meiva.shell.sessions.list():
            time.sleep(0.1)
        assert session_id not in meiva.shell.sessions.list()
    finally:
        with contextlib.suppress(ValueError, RuntimeError):
            meiva.shell.sessions.kill(session_id)


@pytest.mark.flaky
def test_run_background_follows_meiva_cwd_and_allows_override(
    _agent_row: int, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from meiva.sdk_surface import process_context

    tracked = tmp_path / "bg-tracked"
    override = tmp_path / "bg-override"
    tracked.mkdir()
    override.mkdir()

    def _run_and_read_pwd(name: str, *, cwd: Path | None = None) -> str:
        sid, output_path = meiva.shell.run_background("pwd", name=name, cwd=cwd, timeout=120)
        try:
            log_path = Path(output_path)
            deadline = time.monotonic() + 15
            log = ""
            while time.monotonic() < deadline and "[exit 0]" not in log:
                time.sleep(0.1)
                log = log_path.read_text()
            assert log.strip().endswith("[exit 0]"), log
            return log
        finally:
            with contextlib.suppress(ValueError, RuntimeError):
                meiva.shell.sessions.kill(sid)

    process_context.set_state(SimpleNamespace(cwd=str(tracked)))
    process_context.set_state_update({})
    try:
        tracked_log = _run_and_read_pwd("test-bg-tracked")
        assert str(tracked.resolve()) in tracked_log, tracked_log

        override_log = _run_and_read_pwd("test-bg-override", cwd=override)
        assert str(override.resolve()) in override_log, override_log
    finally:
        process_context.unbind_exec_turn()
