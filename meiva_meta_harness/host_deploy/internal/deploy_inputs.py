"""Deterministic build-input digests used to skip rebuilds of unchanged components."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Final

INPUT_MARKER: Final[str] = ".meiva-input-digest.json"
_SKIP_DIRS: Final[frozenset[str]] = frozenset({"node_modules", ".next", ".git", "__pycache__"})


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(root: Path) -> str:
    """Digest of relative paths, exec bits and contents; ignores mtimes and build outputs."""
    outer = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for filename in sorted(filenames):
            if filename == INPUT_MARKER:
                continue
            path = Path(dirpath) / filename
            if path.is_symlink():
                entry = f"L {path.relative_to(root)} {path.readlink()}\n"
            else:
                exec_bit = int(bool(path.stat().st_mode & 0o111))
                entry = f"F {path.relative_to(root)} {exec_bit} {_file_sha256(path)}\n"
            _ = outer.update(entry.encode("utf-8"))
    return outer.hexdigest()
