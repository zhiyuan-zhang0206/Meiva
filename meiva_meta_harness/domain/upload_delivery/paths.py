# meiva:note
# Traversal guard and upload limits.

from __future__ import annotations

from pathlib import Path


# meiva:note
# Traversal-safe resolution of an upload name inside one directory: a name that escapes it
# (`..`, an absolute path, a separator that survived) raises `ValueError`, so a crafted url or
# filename cannot reach an arbitrary file.
def resolve_upload_path(directory: Path, name: str) -> Path:
    base = directory.resolve()
    target = (base / name).resolve()
    if target == base or not target.is_relative_to(base):
        raise ValueError(f"upload name {name!r} escapes the upload directory {base}")
    return target


# ── upload limits (audit round-2 security P1-2) ─────────────────────────────
# The upload endpoint is the gateway's one authenticated user->disk write
# surface. Without caps it is an unlimited write-to-disk DoS (any caller with
# a session/Bearer can fill the disk) and its serve-back path can hand a
# browser a rendered HTML/SVG payload (stored XSS). These constants bound the
# write; `serve_upload` headers bound the serve-back. Deliberately constants,
# not config: a limit that can be tuned away per-cluster is a limit that
# silently disappears; users who need more change the constant.
MAX_AGENT_UPLOAD_BYTES = 500 * 1024 * 1024  # total per agent (quota)
MAX_AGENT_UPLOAD_FILES = 1000  # file count per agent (inode-ish bound)
