"""Expose the installed MMHR console through the Host release selector."""

from __future__ import annotations

import os
from pathlib import Path

from .fs_ops import atomic_symlink
from .internal.shared_pools import RUST_BIN_DIR

_RUST_MEIVA_BINARY = "meiva"


def write_release_entry(release_dir: Path) -> Path:
    """Link the release entry to `<release>/rust-bin/meiva` when staged, else the wheel console."""
    script = release_dir / "bin" / "meiva"
    rust_entry = release_dir / RUST_BIN_DIR / _RUST_MEIVA_BINARY
    target = (
        Path("..") / RUST_BIN_DIR / _RUST_MEIVA_BINARY
        if rust_entry.is_file() and os.access(rust_entry, os.X_OK)
        else Path("../.venv/bin/meiva")
    )
    atomic_symlink(script, target)
    return script


__all__ = ["write_release_entry"]
