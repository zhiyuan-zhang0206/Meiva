from __future__ import annotations

import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from math import isfinite
from pathlib import Path

from base.host.atomic_io import fsync_parent
from scripts.data_plane_ops.authority_conversion.manifests import publish_manifest
from scripts.data_plane_ops.authority_conversion.plan import plan_manifest
from scripts.data_plane_ops.authority_conversion.publication_source import prepare_publications
from scripts.data_plane_ops.authority_conversion.source import read_cut
from scripts.data_plane_ops.authority_conversion.stage_publications import (
    PublicationStage,
    stage_publications,
)


def preflight(
    source: Path,
    *,
    expected_sha256: str,
    staging_dir: Path,
    sync_parent: Callable[[Path], None] = fsync_parent,
    publication_stage: PublicationStage | None = None,
) -> bool:
    cut = read_cut(source.read_bytes(), expected_sha256=expected_sha256)
    publications, forms = prepare_publications(cut)
    content, refused = plan_manifest(cut, publication_forms=forms)
    publish_manifest(staging_dir / "source-manifest.json", content, sync_parent=sync_parent)
    if publication_stage is not None and not refused:
        stage_publications(
            cut, staging_dir=staging_dir, stage=publication_stage, publications=publications
        )
    return refused


class _Args(Namespace):
    source: Path
    sha256: str
    staging_dir: Path
    stage_publications: bool
    cluster_id: str | None
    local_node: str | None
    sqlite_timeout_s: float


def _parse_args(argv: list[str]) -> tuple[ArgumentParser, _Args]:
    parser = ArgumentParser(
        description="Preflight a frozen source cut and optionally stage its publications."
    )
    _ = parser.add_argument("source", type=Path, help="offline NDJSON source cut")
    _ = parser.add_argument("--sha256", required=True, help="reviewed SHA-256 of the source bytes")
    _ = parser.add_argument(
        "--staging-dir", required=True, type=Path, help="dedicated private directory"
    )
    _ = parser.add_argument(
        "--stage-publications",
        action="store_true",
        help="write inactive publication and seen databases",
    )
    _ = parser.add_argument("--cluster-id", help="explicit destination cluster ID")
    _ = parser.add_argument("--local-node", help="explicit destination node")
    _ = parser.add_argument(
        "--sqlite-timeout-s", type=float, default=5.0, help="SQLite writer wait in seconds"
    )
    return parser, parser.parse_args(argv, namespace=_Args())


def main(argv: list[str]) -> int:
    parser, args = _parse_args(argv)
    stage = None
    if args.stage_publications:
        if (
            not args.cluster_id
            or not args.cluster_id.strip()
            or not args.local_node
            or not args.local_node.strip()
        ):
            parser.error("--stage-publications requires --cluster-id and --local-node")
        if not isfinite(args.sqlite_timeout_s) or args.sqlite_timeout_s < 0:
            parser.error("--sqlite-timeout-s must be finite and nonnegative")
        stage = PublicationStage(
            args.cluster_id,
            args.local_node,
            sys.platform == "darwin",
            args.sqlite_timeout_s,
        )
    elif args.cluster_id is not None or args.local_node is not None:
        parser.error("--cluster-id and --local-node require --stage-publications")
    try:
        refused = preflight(
            args.source,
            expected_sha256=args.sha256,
            staging_dir=args.staging_dir,
            publication_stage=stage,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f"Offline conversion refused: {exc}\n")
    return int(refused)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
