from __future__ import annotations

import stat
from pathlib import Path

import pytest

from meiva_meta_harness.desktop.rust_bridge_bin import (
    RUST_MCP_BRIDGE_ENV,
    resolve_mcp_bridge_command,
)


def _touch_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_requires_an_executable_bridge(tmp_path: Path) -> None:
    python = tmp_path / ".venv" / "bin" / "python"
    with pytest.raises(FileNotFoundError, match=r"meiva-mcp-bridge.*MEIVA_RUST_MCP_BRIDGE"):
        _ = resolve_mcp_bridge_command("browser", python=python, environ={}, base_dir=tmp_path)


def test_uses_installed_sibling_binary(tmp_path: Path) -> None:
    python = tmp_path / ".venv" / "bin" / "python"
    binary = _touch_executable(tmp_path / "rust_bridge" / "meiva-mcp-bridge")
    assert resolve_mcp_bridge_command("computer", python=python, environ={}, base_dir=tmp_path) == (
        binary,
        ("--kind", "computer"),
    )


def test_explicit_env_path_selects_binary_or_fails_fast(tmp_path: Path) -> None:
    python = tmp_path / ".venv" / "bin" / "python"
    custom = _touch_executable(tmp_path / "bin" / "custom-bridge")
    assert resolve_mcp_bridge_command(
        "browser",
        python=python,
        environ={RUST_MCP_BRIDGE_ENV: str(custom)},
        base_dir=tmp_path,
    ) == (custom, ("--kind", "browser"))
    non_executable = tmp_path / "not-executable"
    non_executable.touch()
    for invalid in (non_executable, tmp_path / "missing-bridge"):
        with pytest.raises(FileNotFoundError, match="non-executable or missing"):
            _ = resolve_mcp_bridge_command(
                "browser", python=python, environ={RUST_MCP_BRIDGE_ENV: str(invalid)}
            )


def test_prefers_release_rust_bin_from_python_before_installed_sibling(tmp_path: Path) -> None:
    release = tmp_path / "releases" / "rel-1"
    python = _touch_executable(release / ".venv" / "bin" / "python")
    staged = _touch_executable(release / "rust-bin" / "meiva-mcp-bridge")
    sibling_dir = tmp_path / "desktop"
    _ = _touch_executable(sibling_dir / "rust_bridge" / "meiva-mcp-bridge")

    assert resolve_mcp_bridge_command(
        "browser",
        python=python,
        environ={},
        base_dir=sibling_dir,
    ) == (staged, ("--kind", "browser"))
    assert resolve_mcp_bridge_command(
        "computer",
        python=python,
        environ={},
    ) == (staged, ("--kind", "computer"))
