"""Opt-in command resolver for the Rust `meiva-mcp-bridge` stdio wrapper.

Checks release-staged `<release_dir>/rust-bin/meiva-mcp-bridge` (matching
`meiva_meta_harness/host_deploy/internal/shared_pools.py:RUST_BIN_DIR`) first, then an
installed sibling binary at `rust_bridge/meiva-mcp-bridge`. When
`MEIVA_RUST_MCP_BRIDGE` is set to an executable path, that path is used; when
truthy (`1`/`true`/`yes`/`on`), `rust_bridge/target/release/meiva-mcp-bridge`
is also searched; when falsy (`0`/`false`/`no`/`off`), the Python wrapper is
forced. Otherwise falls back transparently to the stdlib-only Python wrapper.
"""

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

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _release_dir_from_python(python: Path) -> Path | None:
    if python.parent.name == "bin" and python.parent.parent.name == ".venv":
        return python.parent.parent.parent
    return None


def _release_binary(release_root: Path) -> Path:
    return release_root / _RUST_BIN_DIR / _BRIDGE_BINARY_NAME


def _installed_binary(base_dir: Path) -> Path:
    return base_dir / "rust_bridge" / _BRIDGE_BINARY_NAME


def _cargo_release_binary(base_dir: Path) -> Path:
    return base_dir / "rust_bridge" / "target" / "release" / _BRIDGE_BINARY_NAME


def _first_executable(candidates: tuple[Path, ...]) -> Path | None:
    for candidate in candidates:
        if _is_executable(candidate):
            return candidate
    return None


def resolve_mcp_bridge_command(
    kind: BridgeKind,
    *,
    python: Path,
    environ: Mapping[str, str],
    base_dir: Path | None = None,
    release_dir: Path | None = None,
) -> tuple[Path, tuple[str, ...]]:
    """Return `(command, args)` for the stdio MCP bridge of `kind`."""
    python_cmd = (python, ("-m", f"meiva_meta_harness.desktop.{kind}.mcp_wrapper"))
    root = Path(__file__).resolve().parent if base_dir is None else base_dir
    rel = (
        release_dir
        if release_dir is not None
        else (_release_dir_from_python(python) if base_dir is None else None)
    )
    default_candidates = (
        *(() if rel is None else (_release_binary(rel),)),
        _installed_binary(root),
    )

    raw = (environ.get(RUST_MCP_BRIDGE_ENV) or "").strip()
    lowered = raw.lower()
    if lowered in _FALSE_VALUES:
        return python_cmd
    if lowered in _TRUE_VALUES:
        found = _first_executable((*default_candidates, _cargo_release_binary(root)))
        return python_cmd if found is None else (found, ("--kind", kind))
    if raw:
        explicit = Path(raw).expanduser()
        if not _is_executable(explicit):
            raise FileNotFoundError(
                f"{RUST_MCP_BRIDGE_ENV} points to non-executable or missing binary: {explicit}"
            )
        return (explicit, ("--kind", kind))
    found = _first_executable(default_candidates)
    return python_cmd if found is None else (found, ("--kind", kind))
