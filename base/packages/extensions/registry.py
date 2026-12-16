"""The extension kind vocabulary and the deterministic package archive.

`ExtensionKind` names what a package carries and mirrors `install_registry.PackageType`.
`pack_tree` is the deterministic tar of a package tree: entries sorted by path, and every
mtime/uid/gid/mode normalized, so packing the same tree twice yields the same bytes.
`unpack_tree` extracts such an archive and refuses any entry that escapes the destination.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Literal

from base.packages.extensions.install_registry import IGNORED_NAMES

ExtensionKind = Literal["skill", "plugin", "mcp"]
"""What a package carries. Mirrors `install_registry.PackageType`."""

__all__ = ["ExtensionKind", "pack_tree", "unpack_tree"]


def pack_tree(root: Path) -> bytes:
    """Deterministic tar of every file under `root`, `IGNORED_NAMES` excluded.

    Byte-identical for identical content: entries are emitted in sorted path
    order and every mtime, uid, gid, uname, gname and mode is normalized. The
    blob is content-addressed, so a tar that varied with the filesystem's
    timestamps would store different bytes under the same `content_hash` and
    make "does this blob already exist" answer differently on two machines.

    Directories are not emitted — `unpack_tree` creates parents as needed, and
    an empty directory carries no extension content.
    """
    files = sorted(
        f
        for f in root.rglob("*")
        if f.is_file() and not any(part in IGNORED_NAMES for part in f.relative_to(root).parts)
    )
    buf = io.BytesIO()
    # No compression: these are small text trees, and an uncompressed tar keeps
    # the bytes a pure function of the content (gzip embeds an mtime).
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for f in files:
            info = tarfile.TarInfo(name=f.relative_to(root).as_posix())
            data = f.read_bytes()
            info.size = len(data)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            # 0o644 for everything: an execute bit that varied by machine would
            # change the archive bytes for identical content.
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def unpack_tree(archive: bytes, dest: Path) -> None:
    """Extract `archive` into `dest`, refusing any entry that escapes it.

    A blob is content that arrived from outside this cluster, so the path
    traversal check is not ceremony: a `../` entry would let an install write
    outside the extension's own directory.
    """
    dest.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            target = (dest / member.name).resolve()
            if not target.is_relative_to(resolved_dest):
                raise ValueError(
                    f"extension archive entry {member.name!r} escapes the destination "
                    f"directory — refusing to extract"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = tar.extractfile(member)
            assert extracted is not None  # noqa: S101 — isfile() members always extract
            target.write_bytes(extracted.read())
