"""Desktop and MCP launch boundaries must always pass their environment explicitly."""

import ast
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SITES = (
    ("services/desktop/browser/daemon.py", "spawn_logged", "env"),
    ("services/desktop/browser/mcp_companion.py", "spawn", "env"),
    ("services/desktop/browser/mcp_upstream.py", "StdioServerParameters", "env"),
    ("services/desktop/browser/routing/ssh_upload.py", "open_stdio_child", "env"),
    ("services/desktop/remote/ssh_tunnel.py", "spawn", "env"),
    ("meiva/mcps/_daemon.py", "StdioServerParameters", "env"),
    (
        "services/agent_runner/agent_host/invocation/provider/desktop_mcps.py",
        "StdioMcpServer",
        "env",
    ),
    ("services/agent_runner/host_deploy/plist.py", "UnitLaunch", "environment"),
)


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


@pytest.mark.parametrize(("path", "launcher", "keyword"), _SITES)
def test_launchers_declare_an_explicit_environment(path: str, launcher: str, keyword: str) -> None:
    tree = ast.parse((_REPO / path).read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == launcher
    ]
    assert calls, f"{path}: update audit for the renamed or removed launcher {launcher}"
    for call in calls:
        assert any(
            arg.arg == keyword
            and not (isinstance(arg.value, ast.Constant) and arg.value.value is None)
            for arg in call.keywords
        ), f"{path}:{call.lineno}: {launcher} inherits its environment"
