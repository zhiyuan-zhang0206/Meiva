from __future__ import annotations

import sys
from pathlib import Path

from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from meiva.shell.sessions import session_host


def test_session_host_projects_the_callers_launch_facts() -> None:
    host = session_host(
        {
            HOST_SDK_SOCKET_ENV: "/caller/sdk.sock",
            "PATH": "/caller/bin",
            "DEEPSEEK_API_KEY": "secret",
        }
    )
    assert host.launch_facts[HOST_SDK_SOCKET_ENV] == "/caller/sdk.sock"
    assert {"PATH", "DEEPSEEK_API_KEY"}.isdisjoint(host.launch_facts)
    assert "VIRTUAL_ENV" in host.launch_facts
    assert Path(host.launch_facts["MEIVA_PYTHON"]).name == "meiva_python.sh"
    assert host.launch_facts["MEIVA_PYTHON_EXECUTABLE"] == sys.executable
