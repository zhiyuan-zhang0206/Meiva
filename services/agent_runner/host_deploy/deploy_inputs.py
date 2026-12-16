"""Deterministic build-input digests used to skip rebuilds of unchanged components."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .fs_ops import write_text_atomic

INPUT_MARKER: Final[str] = ".meiva-input-digest.json"
_SKIP_DIRS: Final[frozenset[str]] = frozenset({"node_modules", ".next", ".git", "__pycache__"})
_BACKEND_LOCK_FILES: Final[tuple[str, ...]] = ("pyproject.toml", "uv.lock")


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


def web_build_digest(web_root: Path, *, build_env_key: str) -> str:
    """Web build input: the ui/web tree plus the toolchain and gateway settings baked into it."""
    outer = hashlib.sha256()
    outer.update(tree_digest(web_root).encode("utf-8"))
    outer.update(b"\0" + build_env_key.encode("utf-8"))
    return outer.hexdigest()


def backend_lock_digest(source_root: Path) -> str | None:
    """Digest of ``pyproject.toml`` + ``uv.lock``; ``None`` when either is absent."""
    outer = hashlib.sha256()
    for name in _BACKEND_LOCK_FILES:
        path = source_root / name
        if not path.is_file():
            return None
        outer.update(f"{name}:{_file_sha256(path)}\n".encode())
    return outer.hexdigest()


def read_input_marker(release_dir: Path) -> dict[str, str]:
    path = release_dir / INPUT_MARKER
    if not path.is_file():
        return {}
    try:
        doc = object_of(json.loads, path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not is_object_dict(doc):
        return {}
    return {k: v for k, v in doc.items() if isinstance(v, str)}


def write_input_marker(release_dir: Path, digests: dict[str, str]) -> None:
    write_text_atomic(
        release_dir / INPUT_MARKER, json.dumps(digests, indent=2, sort_keys=True) + "\n"
    )
