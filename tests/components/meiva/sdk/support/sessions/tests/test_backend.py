from __future__ import annotations

import json
import shlex
import sys
import time
from pathlib import Path

import pytest

from base.paths.tests.homes import short_unit_home as short_unit_home
from meiva.support.sessions.backend import PtySessionBackend, get_shell_backend
from meiva.support.sessions.env_forwarding import cwd_is_inside_checkout
from meiva.support.sessions.pty.client import PtyClientConfig
from meiva_meta_harness.pty_sessions.tests.pty_service import PtyServiceProcess, service_socket
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service


def test_the_shell_backend_logs_under_the_home_it_is_given(tmp_path: Path) -> None:
    assert get_shell_backend(home=tmp_path).session_log_path("meiva-x") == (
        tmp_path / "logs" / "meiva-x.out.log"
    )


@pytest.mark.parametrize(
    ("relative_cwd", "projection", "expected_venv"),
    [
        ("checkout/nested", "default", "checkout"),
        ("checkout/.worktrees/task", "default", None),
        ("checkout/.claude/worktrees/task", "default", None),
        ("workspace", "default", None),
        ("workspace", "empty", None),
        ("workspace", "explicit", "explicit"),
    ],
)
def test_pty_child_virtual_env_projection(
    pty_service: PtyServiceProcess,
    unit_home: Path,
    relative_cwd: str,
    projection: str,
    expected_venv: str | None,
) -> None:
    checkout = unit_home / "checkout"
    cwd = unit_home / relative_cwd
    cwd.mkdir(parents=True)
    pty_service.stop()
    service = PtyServiceProcess(
        unit_home,
        {
            "VIRTUAL_ENV": str(unit_home / "foreign" / ".venv"),
            "PTY_AMBIENT_SENTINEL": "preserved",
        },
    )
    service.start()
    backend = PtySessionBackend(
        config=PtyClientConfig(socket_path=service_socket()), home=unit_home
    )
    name = "meiva-test-venv-projection"
    report = unit_home / "child-env.json"
    code = (
        "import json, os; from pathlib import Path; "
        f"report = Path({str(report)!r}); pending = report.with_suffix('.tmp'); "
        "pending.write_text(json.dumps("
        "{key: os.environ.get(key) for key in "
        "('VIRTUAL_ENV', 'PTY_AMBIENT_SENTINEL')})); pending.replace(report)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    env = {"VIRTUAL_ENV": "/explicit/venv"}
    try:
        if projection == "default":
            projected = (
                {"VIRTUAL_ENV": str(checkout / ".venv")}
                if cwd_is_inside_checkout(cwd, checkout)
                else {}
            )
            assert backend.new_session(name, "", cwd, env=projected)
        else:
            assert backend.new_session(name, "", cwd, env=env if projection == "explicit" else {})
        backend.send(name, command)
        backend.send_keys(name, "Enter")
        deadline = time.monotonic() + 15
        while not report.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert report.exists(), backend.capture_pane(name)
        child_env = json.loads(report.read_text())
        expected = {"checkout": str(checkout / ".venv"), "explicit": "/explicit/venv", None: None}
        assert child_env["VIRTUAL_ENV"] == expected[expected_venv]
        assert child_env["PTY_AMBIENT_SENTINEL"] is None
    finally:
        backend.kill_session(name)
        service.stop()
