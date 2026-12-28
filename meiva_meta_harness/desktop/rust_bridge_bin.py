"""Locate the required desktop MCP stdio bridge for an external harness."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

RUST_MCP_BRIDGE_ENV = "MEIVA_RUST_MCP_BRIDGE"
# Mirrors meiva_meta_harness/host_deploy/internal/shared_pools.py:RUST_BIN_DIR (desktop cannot import host_deploy).
_RUST_BIN_DIR = "rust-bin"
_BRIDGE_BINARY_NAME = "meiva-mcp-bridge"
BridgeKind = Literal["browser", "computer"]


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def resolve_mcp_bridge_command(
    kind: BridgeKind,
    *,
    python: Path,
    environ: Mapping[str, str],
    base_dir: Path | None = None,
) -> tuple[Path, tuple[str, ...]]:
    """Resolve the release binary or an explicitly selected development build."""
    args = ("--kind", kind)
    if raw := environ.get(RUST_MCP_BRIDGE_ENV, "").strip():
        explicit = Path(raw).expanduser()
        if not _is_executable(explicit):
            raise FileNotFoundError(
                f"{RUST_MCP_BRIDGE_ENV} points to non-executable or missing binary: {explicit}"
            )
        return explicit, args

    venv = python.parent.parent
    if python.parent.name == "bin" and venv.name == ".venv":
        staged = venv.parent / _RUST_BIN_DIR / _BRIDGE_BINARY_NAME
        if _is_executable(staged):
            return staged, args
    root = Path(__file__).resolve().parent if base_dir is None else base_dir
    installed = root / "rust_bridge" / _BRIDGE_BINARY_NAME
    if _is_executable(installed):
        return installed, args
    raise FileNotFoundError(
        f"Required {_BRIDGE_BINARY_NAME} executable is missing or lacks execute permission. "
        f"Install the release bridge or set {RUST_MCP_BRIDGE_ENV} to an executable path."
    )
