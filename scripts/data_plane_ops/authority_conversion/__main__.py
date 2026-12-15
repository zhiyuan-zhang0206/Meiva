from __future__ import annotations

import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from math import isfinite
from pathlib import Path

from base.host.atomic_io import fsync_parent
from scripts.data_plane_ops.authority_conversion.manifests import publish_manifest
from scripts.data_plane_ops.authority_conversion.placement_input import (
    PlacementInputs,
    prepare_origins,
)
from scripts.data_plane_ops.authority_conversion.plan import alias_manifest, plan_manifest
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
    legacy_alias_cluster: str | None = None,
) -> bool:
    cut = read_cut(source.read_bytes(), expected_sha256=expected_sha256)
    publications, forms = prepare_publications(cut)
    content, refused = plan_manifest(cut, publication_forms=forms)
    origins = None
    if (
        not refused
        and publication_stage is not None
        and publication_stage.placement_inputs is not None
    ):
        origins = prepare_origins(
            cut,
            inputs=publication_stage.placement_inputs,
            cluster_id=publication_stage.cluster_id,
            local_node=publication_stage.local_node,
        )
    publish_manifest(staging_dir / "source-manifest.json", content, sync_parent=sync_parent)
    if legacy_alias_cluster is not None and not refused:
        publish_manifest(
            staging_dir / "legacy-agent-aliases.json",
            alias_manifest(cut, cluster=legacy_alias_cluster),
            sync_parent=sync_parent,
        )
    if publication_stage is not None and not refused:
        stage_publications(
            cut,
            staging_dir=staging_dir,
            stage=publication_stage,
            publications=publications,
            origins=origins,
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
    placement_input: list[str] | None
    legacy_alias_cluster: str | None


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
    _ = parser.add_argument(
        "--legacy-alias-cluster",
        help="write an unsigned legacy Agent alias payload for this cluster",
    )
    _ = parser.add_argument("--local-node", help="explicit destination node")
    _ = parser.add_argument(
        "--sqlite-timeout-s", type=float, default=5.0, help="SQLite writer wait in seconds"
    )
    _ = parser.add_argument(
        "--placement-input",
        nargs=3,
        metavar=("PLAN", "SHA256", "EVIDENCE_DIR"),
        help="independently reviewed legacy owner plan and signed placement evidence",
    )
    return parser, parser.parse_args(argv, namespace=_Args())


def _publication_stage(parser: ArgumentParser, args: _Args) -> PublicationStage | None:
    if not args.stage_publications:
        if (
            args.cluster_id is not None
            or args.local_node is not None
            or args.placement_input is not None
        ):
            parser.error("destination and placement options require --stage-publications")
        return None
    cluster_id = args.cluster_id
    local_node = args.local_node
    if cluster_id is None or not cluster_id.strip() or local_node is None or not local_node.strip():
        parser.error("--stage-publications requires --cluster-id and --local-node")
    if not isfinite(args.sqlite_timeout_s) or args.sqlite_timeout_s < 0:
        parser.error("--sqlite-timeout-s must be finite and nonnegative")
    placement = None
    if args.placement_input is not None:
        plan, digest, directory = args.placement_input
        placement = PlacementInputs(Path(plan), digest, Path(directory))
    return PublicationStage(
        cluster_id, local_node, sys.platform == "darwin", args.sqlite_timeout_s, placement
    )


def main(argv: list[str]) -> int:
    parser, args = _parse_args(argv)
    stage = _publication_stage(parser, args)
    try:
        refused = preflight(
            args.source,
            expected_sha256=args.sha256,
            staging_dir=args.staging_dir,
            publication_stage=stage,
            legacy_alias_cluster=args.legacy_alias_cluster,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f"Offline conversion refused: {exc}\n")
    return int(refused)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
