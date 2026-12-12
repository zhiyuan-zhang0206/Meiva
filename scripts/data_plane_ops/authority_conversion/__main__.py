from __future__ import annotations

import os
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from pathlib import Path

from base.host.atomic_io import fsync_parent
from base.host.private_storage import create_private_bytes
from scripts.data_plane_ops.authority_conversion.plan import plan_manifest
from scripts.data_plane_ops.authority_conversion.source import CutError, read_cut


def preflight(
    source: Path,
    *,
    expected_sha256: str,
    staging_dir: Path,
    sync_parent: Callable[[Path], None] = fsync_parent,
) -> bool:
    cut = read_cut(source.read_bytes(), expected_sha256=expected_sha256)
    content, refused = plan_manifest(cut)
    manifest = staging_dir / "source-manifest.json"
    try:
        create_private_bytes(manifest, content, sync_parent=sync_parent)
    except FileExistsError:
        with manifest.open("rb") as published:
            if published.read() != content:
                raise CutError("staging manifest differs from the frozen source plan") from None
            os.fsync(published.fileno())
        sync_parent(manifest)
    return refused


class _Args(Namespace):
    source: Path
    sha256: str
    staging_dir: Path


def main(argv: list[str]) -> int:
    parser = ArgumentParser(description="Create or verify the immutable source preflight manifest.")
    _ = parser.add_argument("source", type=Path, help="offline NDJSON source cut")
    _ = parser.add_argument("--sha256", required=True, help="reviewed SHA-256 of the source bytes")
    _ = parser.add_argument(
        "--staging-dir", required=True, type=Path, help="dedicated private directory"
    )
    args = parser.parse_args(argv, namespace=_Args())
    try:
        refused = preflight(args.source, expected_sha256=args.sha256, staging_dir=args.staging_dir)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Offline preflight refused: {exc}\n")
    return int(refused)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
