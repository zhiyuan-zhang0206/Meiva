from __future__ import annotations

import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from hashlib import sha256
from math import isfinite
from pathlib import Path

from base.host.atomic_io import fsync_parent
from scripts.data_plane_ops.authority_conversion.manifests import publish_manifest
from scripts.data_plane_ops.authority_conversion.native_source import prepare_native
from scripts.data_plane_ops.authority_conversion.placement_input import (
    PlacementInputs,
    prepare_origins,
)
from scripts.data_plane_ops.authority_conversion.plan import RowRejections, plan_manifest
from scripts.data_plane_ops.authority_conversion.provider_source import prepare_providers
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
    providers = None
    native = None
    failures: RowRejections = {}
    if not refused and publication_stage is not None:
        if publication_stage.claude_records is not None:
            providers, provider_rejections = prepare_providers(
                cut, root=publication_stage.claude_records
            )
            failures.update(provider_rejections)
        if publication_stage.native_checkpoints:
            native, native_rejections = prepare_native(cut)
            failures.update(native_rejections)
    if failures:
        evidence, _ = plan_manifest(cut, publication_forms=forms, additional_rejections=failures)
        refusal_path = staging_dir / f"refused-evidence-{sha256(evidence).hexdigest()}.json"
        publish_manifest(refusal_path, evidence, sync_parent=sync_parent)
        return True
    publish_manifest(staging_dir / "source-manifest.json", content, sync_parent=sync_parent)
    if publication_stage is not None and not refused:
        stage_publications(
            cut,
            staging_dir=staging_dir,
            stage=publication_stage,
            publications=publications,
            origins=origins,
            providers=providers,
            native=native,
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
    claude_records: Path | None
    stage_native_checkpoints: bool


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
    _ = parser.add_argument(
        "--placement-input",
        nargs=3,
        metavar=("PLAN", "SHA256", "EVIDENCE_DIR"),
        help="independently reviewed legacy owner plan and signed placement evidence",
    )
    _ = parser.add_argument(
        "--claude-records",
        type=Path,
        help="root of the isolated per-agent Claude record and workspace copies",
    )
    _ = parser.add_argument(
        "--stage-native-checkpoints",
        action="store_true",
        help="stage and cold-read frozen native checkpoint rows",
    )
    return parser, parser.parse_args(argv, namespace=_Args())


def _placement_inputs(parser: ArgumentParser, args: _Args) -> PlacementInputs | None:
    if args.placement_input is None:
        if args.claude_records is not None or args.stage_native_checkpoints:
            parser.error("provider and native staging require --placement-input")
        return None
    plan, digest, directory = args.placement_input
    return PlacementInputs(Path(plan), digest, Path(directory))


def _publication_stage(parser: ArgumentParser, args: _Args) -> PublicationStage | None:
    if not args.stage_publications:
        if args.stage_native_checkpoints or any(
            option is not None
            for option in (
                args.cluster_id,
                args.local_node,
                args.placement_input,
                args.claude_records,
            )
        ):
            parser.error("destination and evidence options require --stage-publications")
        return None
    cluster_id = args.cluster_id
    local_node = args.local_node
    if cluster_id is None or not cluster_id.strip() or local_node is None or not local_node.strip():
        parser.error("--stage-publications requires --cluster-id and --local-node")
    if not isfinite(args.sqlite_timeout_s) or args.sqlite_timeout_s < 0:
        parser.error("--sqlite-timeout-s must be finite and nonnegative")
    placement = _placement_inputs(parser, args)
    return PublicationStage(
        cluster_id,
        local_node,
        sys.platform == "darwin",
        args.sqlite_timeout_s,
        placement,
        args.claude_records,
        args.stage_native_checkpoints,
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
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f"Offline conversion refused: {exc}\n")
    return int(refused)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
