from __future__ import annotations

import json
import shlex
import sys
import time
from pathlib import Path

import pytest

from base.clock import SYSTEM_TIMERS
from base.config.domains.services.settings import ServiceSettings
from base.host.env.registry import process_environment
from base.paths.tests.homes import short_unit_home as short_unit_home
from base.sessions.backend import (
    PosixProcSessionBackend,
    PtySessionBackend,
    get_backend,
    get_shell_backend,
)
from base.sessions.env_forwarding import cwd_is_inside_checkout, forward_env_dict
from base.sessions.protocol import SessionBackend
from base.sessions.pty.client import PtyClientConfig
from base.sessions.pty.tests.pty_service import PtyServiceProcess, service_socket
from base.sessions.pty.tests.pty_service import pty_service as pty_service

SERVICES = ServiceSettings.from_environment({})


def test_get_backend_returns_platform_appropriate_backend(tmp_path: Path):
    assert isinstance(
        get_backend(timers=SYSTEM_TIMERS, home=tmp_path, services=SERVICES), PosixProcSessionBackend
    )


def test_get_shell_backend_returns_platform_appropriate_backend(tmp_path: Path):
    shell = get_shell_backend(home=tmp_path)
    assert isinstance(shell, PtySessionBackend)
    assert not isinstance(
        get_backend(timers=SYSTEM_TIMERS, home=tmp_path, services=SERVICES), PtySessionBackend
    )


def test_the_backends_log_under_the_home_they_are_given(tmp_path: Path):
    assert get_shell_backend(home=tmp_path).session_log_path("meiva-x") == (
        tmp_path / "logs" / "meiva-x.out.log"
    )
    assert get_backend(timers=SYSTEM_TIMERS, home=tmp_path, services=SERVICES).session_log_path(
        "meiva-x"
    ) == (tmp_path / "logs" / "meiva-x.out.log")


def test_get_backend_is_a_session_backend(tmp_path: Path):
    backend = get_backend(timers=SYSTEM_TIMERS, home=tmp_path, services=SERVICES)
    assert isinstance(backend, SessionBackend)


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
        "('VIRTUAL_ENV', 'PTY_AMBIENT_SENTINEL', 'MEIVA_DB_URL')})); pending.replace(report)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    env = {"VIRTUAL_ENV": "/explicit/venv", "MEIVA_DB_URL": "runner-override"}
    try:
        if projection == "default":
            projected = forward_env_dict(
                process_environment(),
                activate_venv=cwd_is_inside_checkout(cwd, checkout),
                venv=checkout / ".venv",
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
        assert child_env["PTY_AMBIENT_SENTINEL"] == "preserved"
        if projection == "explicit":
            assert child_env["MEIVA_DB_URL"] == "runner-override"
    finally:
        backend.kill_session(name)
        service.stop()
