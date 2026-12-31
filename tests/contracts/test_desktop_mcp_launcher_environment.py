"""Desktop and MCP launch boundaries must always pass their environment explicitly."""

import ast
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SITES = (
    ((_REPO / "mmhr/desktop/browser/daemon.py").resolve(), "spawn_logged", "env"),
    ((_REPO / "mmhr/desktop/browser/mcp_companion.py").resolve(), "spawn", "env"),
    ((_REPO / "mmhr/desktop/browser/mcp_upstream.py").resolve(), "StdioServerParameters", "env"),
    ((_REPO / "mmhr/entrypoints/mcp_server.py").resolve(), "StdioServerParameters", "env"),
    (
        (_REPO / "mmhr/agent_host/invocation/provider/desktop_mcps.py").resolve(),
        "StdioMcpServer",
        "env",
    ),
    ((_REPO / "mmhr/host_deploy/plist.py").resolve(), "UnitLaunch", "environment"),
)


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


@pytest.mark.parametrize(
    ("source", "launcher", "keyword"),
    [
        pytest.param(
            source, launcher, keyword, id=f"{source.relative_to(_REPO)}-{launcher}-{keyword}"
        )
        for source, launcher, keyword in _SITES
    ],
)
def test_launchers_declare_an_explicit_environment(
    source: Path, launcher: str, keyword: str
) -> None:
    tree = ast.parse(source.read_text(encoding="utf-8"))
    path = source.relative_to(_REPO)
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
