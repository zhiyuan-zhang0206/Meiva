"""The Host's MCP daemon and user CLI can start without the Agent SDK."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from base.paths import repo_root


def _cold_import(mode: str, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — fixed interpreter and repository-owned probe
        [sys.executable, "-m", "mmhr.entrypoints.tests.mcp_sdk_import_child", mode],
        cwd=repo_root(),
        env={**os.environ, "MEIVA_HOME": str(home)},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_daemon_import_does_not_load_the_sdk(tmp_path: Path) -> None:
    result = _cold_import("daemon", tmp_path)

    assert result.returncode == 0, result.stderr


def test_mcp_list_does_not_load_the_sdk(tmp_path: Path) -> None:
    (tmp_path / "mcp.json").write_text(
        '{"mcpServers":{"local-probe":{"command":"unused"}}}', encoding="utf-8"
    )

    result = _cold_import("cli", tmp_path)

    assert result.returncode == 0, result.stderr
    assert "local-probe  [machine]" in result.stdout
