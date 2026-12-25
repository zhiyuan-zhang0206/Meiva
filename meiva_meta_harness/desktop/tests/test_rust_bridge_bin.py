from __future__ import annotations

import stat
import sys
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


def test_defaults_to_python_wrapper_without_installed_binary(tmp_path: Path) -> None:
    python = Path(sys.executable)
    cmd, args = resolve_mcp_bridge_command("browser", python=python, environ={}, base_dir=tmp_path)
    assert (cmd, args) == (python, ("-m", "meiva_meta_harness.desktop.browser.mcp_wrapper"))


def test_uses_installed_sibling_binary_when_present_unless_disabled(tmp_path: Path) -> None:
    python = Path(sys.executable)
    binary = _touch_executable(tmp_path / "rust_bridge" / "meiva-mcp-bridge")
    assert resolve_mcp_bridge_command("computer", python=python, environ={}, base_dir=tmp_path) == (
        binary,
        ("--kind", "computer"),
    )
    assert resolve_mcp_bridge_command(
        "computer", python=python, environ={RUST_MCP_BRIDGE_ENV: "0"}, base_dir=tmp_path
    ) == (python, ("-m", "meiva_meta_harness.desktop.computer.mcp_wrapper"))


def test_truthy_env_discovers_release_binary_and_ignores_unset_build_dir(tmp_path: Path) -> None:
    python = Path(sys.executable)
    binary = _touch_executable(tmp_path / "rust_bridge" / "target" / "release" / "meiva-mcp-bridge")
    # Unset env must not accidentally flip local test runs that only compiled target/release.
    assert resolve_mcp_bridge_command("browser", python=python, environ={}, base_dir=tmp_path) == (
        python,
        ("-m", "meiva_meta_harness.desktop.browser.mcp_wrapper"),
    )
    assert resolve_mcp_bridge_command(
        "browser", python=python, environ={RUST_MCP_BRIDGE_ENV: "1"}, base_dir=tmp_path
    ) == (binary, ("--kind", "browser"))


def test_explicit_env_path_selects_binary_or_fails_fast(tmp_path: Path) -> None:
    python = Path(sys.executable)
    custom = _touch_executable(tmp_path / "bin" / "custom-bridge")
    assert resolve_mcp_bridge_command(
        "browser",
        python=python,
        environ={RUST_MCP_BRIDGE_ENV: str(custom)},
        base_dir=tmp_path,
    ) == (custom, ("--kind", "browser"))
    with pytest.raises(FileNotFoundError, match="non-executable or missing"):
        _ = resolve_mcp_bridge_command(
            "browser",
            python=python,
            environ={RUST_MCP_BRIDGE_ENV: str(tmp_path / "missing-bridge")},
            base_dir=tmp_path,
        )


def test_prefers_release_rust_bin_from_python_or_explicit_release_dir(tmp_path: Path) -> None:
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
        release_dir=release,
    ) == (staged, ("--kind", "browser"))
    assert resolve_mcp_bridge_command(
        "computer",
        python=python,
        environ={},
    ) == (staged, ("--kind", "computer"))
    assert resolve_mcp_bridge_command(
        "computer",
        python=python,
        environ={RUST_MCP_BRIDGE_ENV: "0"},
        base_dir=sibling_dir,
        release_dir=release,
    ) == (python, ("-m", "meiva_meta_harness.desktop.computer.mcp_wrapper"))
