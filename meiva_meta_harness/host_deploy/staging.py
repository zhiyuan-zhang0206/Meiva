"""Disk headroom required before a release is staged."""

from __future__ import annotations

import shutil

from .contracts import DiskFreeLookup, HostLayout
from .fs_ops import default_disk_free_bytes


def ensure_disk_headroom(
    layout: HostLayout,
    *,
    min_free_mb: int,
    disk_free_bytes: DiskFreeLookup = default_disk_free_bytes,
    keep: str,
) -> None:
    """Require `min_free_mb` on the Host's disk, clearing stale staging entries except `keep`."""
    required_bytes = min_free_mb * 1024 * 1024
    if disk_free_bytes(layout.host_home) >= required_bytes:
        return

    if layout.deploy_staging_dir.is_dir():
        for child in sorted(layout.deploy_staging_dir.iterdir()):
            if child.name == keep:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)

    if disk_free_bytes(layout.host_home) >= required_bytes:
        return

    free_mb = disk_free_bytes(layout.host_home) // (1024 * 1024)
    raise RuntimeError(
        f"Insufficient disk space on {layout.host_home}: {free_mb} MiB free < {min_free_mb} MiB required"
    )
