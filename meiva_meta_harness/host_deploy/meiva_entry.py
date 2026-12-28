"""Expose the installed MMHR console through the Host release selector."""

from __future__ import annotations

import os
from pathlib import Path

from .fs_ops import atomic_symlink
from .internal.shared_pools import RUST_BIN_DIR

_RUST_MEIVA_BINARY = "meiva"


def path_entry_link(user_home: Path) -> Path:
    return user_home / ".local" / "bin" / "meiva"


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


def point_path_entry(user_home: Path, current_link: Path) -> Path:
    """Atomically make the PATH `meiva` resolve through `current`; replaces any stale file or link."""
    link = path_entry_link(user_home)
    atomic_symlink(link, current_link / "bin" / "meiva")
    return link


__all__ = ["path_entry_link", "point_path_entry", "write_release_entry"]
