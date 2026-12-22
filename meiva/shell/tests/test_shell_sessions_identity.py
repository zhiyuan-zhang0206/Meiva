"""Shell sessions are the agent host's: a process without a host connection is refused, never given sessions of its own."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from meiva.support.context.tests.agents import agent_uuid

_PROBE = Path(__file__).with_name("child_sessions_probe.py")


def _run_probe(home: Path, *, agent_id: UUID | None) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("MEIVA_AGENT_ID", HOST_SDK_SOCKET_ENV)}
    env.update(MEIVA_HOME=str(home))
    if agent_id is not None:
        env["MEIVA_AGENT_ID"] = str(agent_id)
    result = subprocess.run(  # noqa: S603 — fixed interpreter and probe script
        [sys.executable, str(_PROBE)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1]


def test_exec_child_without_a_host_connection_is_refused(tmp_path: Path) -> None:
    line = _run_probe(tmp_path, agent_id=None)
    assert line.startswith("REFUSED=Cannot use shell sessions: this process has no agent host")


def test_an_agent_identity_alone_does_not_open_sessions(tmp_path: Path) -> None:
    line = _run_probe(tmp_path, agent_id=agent_uuid(41))
    assert line.startswith("REFUSED=Cannot use shell sessions: this process has no agent host")
