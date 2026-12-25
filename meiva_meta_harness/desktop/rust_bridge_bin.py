"""Opt-in command resolver for the Rust `meiva-mcp-bridge` stdio wrapper.

Selects the Rust binary when `MEIVA_RUST_MCP_BRIDGE` names an executable path,
when `MEIVA_RUST_MCP_BRIDGE` is truthy (`1`/`true`) and a prebuilt binary is found
under `rust_bridge/`, or when an installed sibling binary exists at
`rust_bridge/meiva-mcp-bridge`. Otherwise falls back transparently to the
stdlib-only Python MCP wrapper.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

RUST_MCP_BRIDGE_ENV = "MEIVA_RUST_MCP_BRIDGE"
BridgeKind = Literal["browser", "computer"]

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _installed_binary(base_dir: Path) -> Path:
    return base_dir / "rust_bridge" / "meiva-mcp-bridge"


def _release_binary(base_dir: Path) -> Path:
    return base_dir / "rust_bridge" / "target" / "release" / "meiva-mcp-bridge"


def resolve_mcp_bridge_command(
    kind: BridgeKind,
    *,
    python: Path,
    environ: Mapping[str, str],
    base_dir: Path | None = None,
) -> tuple[Path, tuple[str, ...]]:
    """Return `(command, args)` for the stdio MCP bridge of `kind`."""
    python_cmd = (python, ("-m", f"meiva_meta_harness.desktop.{kind}.mcp_wrapper"))
    root = Path(__file__).resolve().parent if base_dir is None else base_dir
    raw = (environ.get(RUST_MCP_BRIDGE_ENV) or "").strip()
    lowered = raw.lower()
    if lowered in _FALSE_VALUES:
        return python_cmd
    if lowered in _TRUE_VALUES:
        for candidate in (_installed_binary(root), _release_binary(root)):
            if _is_executable(candidate):
                return (candidate, ("--kind", kind))
        return python_cmd
    if raw:
        explicit = Path(raw).expanduser()
        if not _is_executable(explicit):
            raise FileNotFoundError(
                f"{RUST_MCP_BRIDGE_ENV} points to non-executable or missing binary: {explicit}"
            )
        return (explicit, ("--kind", kind))
    installed = _installed_binary(root)
    if _is_executable(installed):
        return (installed, ("--kind", kind))
    return python_cmd
