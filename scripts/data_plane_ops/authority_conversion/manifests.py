from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

from base.host.atomic_io import fsync_parent
from base.host.private_storage import create_private_bytes
from scripts.data_plane_ops.authority_conversion.source import CutError


def manifest_bytes(payload: dict[str, object]) -> bytes:
    return (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()


def publish_manifest(
    path: Path, content: bytes, *, sync_parent: Callable[[Path], None] = fsync_parent
) -> None:
    try:
        create_private_bytes(path, content, sync_parent=sync_parent)
    except FileExistsError:
        with path.open("rb") as published:
            if published.read() != content:
                raise CutError(f"{path.name} differs from the frozen conversion") from None
            os.fsync(published.fileno())
        sync_parent(path)
