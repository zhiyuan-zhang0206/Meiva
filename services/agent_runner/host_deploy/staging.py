from __future__ import annotations

import asyncio
import hashlib
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

import httpx

from base.daemon.http_transport import STREAM_CHUNK_BYTES
from base.host.net.peer_exchange import PeerHTTPStatusError

from .config import LocalDeployConfig
from .contracts import (
    Clock,
    DeployResult,
    DiskFreeLookup,
    HostLayout,
    Monotonic,
    SubprocessRunner,
)
from .deploy_timings import StageRecorder, monotonic_from_clock
from .fs_ops import (
    default_disk_free_bytes,
    default_run_subprocess,
    prune_backups,
    prune_releases,
    read_symlink_target,
    write_deploy_status,
)
from .release_build import BuildOutcome, base_release_available, build_release
from .wire import ReleaseAnnouncement, SignedDeployAction

BundleKind = Literal["full", "delta"]
BundleFetcher = Callable[[BundleKind, Path], Awaitable[None]]


def ensure_disk_headroom(
    layout: HostLayout,
    *,
    min_free_mb: int,
    keep_releases: int,
    disk_free_bytes: DiskFreeLookup = default_disk_free_bytes,
    active_release_id: str | None = None,
) -> None:
    required_bytes = min_free_mb * 1024 * 1024
    if disk_free_bytes(layout.host_home) >= required_bytes:
        return

    if layout.deploy_staging_dir.is_dir():
        for child in sorted(layout.deploy_staging_dir.iterdir()):
            if child.name == active_release_id:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)

    for keep in (keep_releases, 1):
        _ = prune_releases(
            layout.releases_dir,
            current_link=layout.current_link,
            previous_link=layout.previous_link,
            keep=keep,
        )
        _ = prune_backups(layout.backups_dir, keep=keep)
        if disk_free_bytes(layout.host_home) >= required_bytes:
            return

    free_mb = disk_free_bytes(layout.host_home) // (1024 * 1024)
    raise RuntimeError(
        f"Insufficient disk space on {layout.host_home}: {free_mb} MiB free < {min_free_mb} MiB required"
    )


async def _download_bundle_part(
    client: httpx.AsyncClient,
    url: httpx.URL,
    payload: bytes,
    headers: dict[str, str],
    part_path: Path,
    *,
    expected_sha256: str,
    expected_bytes: int,
) -> None:
    digest = hashlib.sha256()
    received = 0
    async with client.stream(
        "POST",
        url,
        content=payload,
        headers=headers,
        follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise PeerHTTPStatusError(response.status_code)
        with part_path.open("wb") as handle:
            async for chunk in response.aiter_raw(chunk_size=STREAM_CHUNK_BYTES):
                if not chunk:
                    continue
                received += len(chunk)
                if received > expected_bytes:
                    raise ValueError(
                        f"Bundle stream exceeded expected size ({received} > {expected_bytes})"
                    )
                digest.update(chunk)
                _ = handle.write(chunk)
    if received != expected_bytes:
        raise ValueError(f"Bundle byte count mismatch: got {received}, expected {expected_bytes}")
    actual_sha = digest.hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError(f"Bundle sha256 mismatch: got {actual_sha}, expected {expected_sha256}")


async def stream_bundle_to_disk(
    client: httpx.AsyncClient,
    url: httpx.URL,
    signed_request: SignedDeployAction,
    dest_tar: Path,
    *,
    expected_sha256: str,
    expected_bytes: int,
    bearer_token: str | None = None,
    peer_host: str | None = None,
) -> None:
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_tar.with_name(dest_tar.name + ".part")
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if peer_host is not None:
        headers["X-Meiva-Peer-Host"] = peer_host
    payload = signed_request.model_dump_json().encode("utf-8")
    try:
        await _download_bundle_part(
            client,
            url,
            payload,
            headers,
            part_path,
            expected_sha256=expected_sha256,
            expected_bytes=expected_bytes,
        )
        _ = part_path.replace(dest_tar)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise


def copy_local_bundle(
    source: Path, dest_tar: Path, *, expected_sha256: str, expected_bytes: int
) -> None:
    """Copy a bundle this host staged as the controller, checked like a streamed one.

    A controller deploying its own host has no peer endpoint for itself; the bundle is already in
    its own `deploy-artifacts`.
    """
    if not source.is_file():
        raise FileNotFoundError(f"bundle artifact not found: {source}")
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_tar.with_name(dest_tar.name + ".part")
    digest = hashlib.sha256()
    received = 0
    try:
        with source.open("rb") as src, part_path.open("wb") as handle:
            while chunk := src.read(STREAM_CHUNK_BYTES):
                received += len(chunk)
                digest.update(chunk)
                _ = handle.write(chunk)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
    actual = digest.hexdigest()
    if received != expected_bytes or actual != expected_sha256:
        part_path.unlink(missing_ok=True)
        if received != expected_bytes:
            raise ValueError(
                f"Bundle byte count mismatch: got {received}, expected {expected_bytes}"
            )
        raise ValueError(f"Bundle sha256 mismatch: got {actual}, expected {expected_sha256}")
    _ = part_path.replace(dest_tar)


async def _prepare(
    *,
    staging_dir: Path,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    announcement: ReleaseAnnouncement,
    fetch_bundle: BundleFetcher,
    run_subprocess: SubprocessRunner,
    recorder: StageRecorder,
    force_rebuild: bool,
) -> tuple[BundleKind, BuildOutcome]:
    use_delta = base_release_available(layout, announcement, run_subprocess)
    kind: BundleKind = "delta" if use_delta else "full"
    bundle_path = staging_dir / f"{kind}.bundle"
    with recorder.stage("bundle_fetch") as meta:
        await fetch_bundle(kind, bundle_path)
        meta["bundle_kind"] = kind
        if bundle_path.is_file():
            meta["bytes"] = bundle_path.stat().st_size
    outcome = await asyncio.to_thread(
        build_release,
        layout=layout,
        config_path=config_path,
        user_home=user_home,
        deploy_cfg=deploy_cfg,
        bundle_path=bundle_path,
        announcement=announcement,
        run_subprocess=run_subprocess,
        recorder=recorder,
        force_rebuild=force_rebuild,
    )
    return kind, outcome


async def prepare_peer_release(
    *,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    announcement: ReleaseAnnouncement,
    fetch_bundle: BundleFetcher,
    clock: Clock,
    run_subprocess: SubprocessRunner = default_run_subprocess,
    disk_free_bytes: DiskFreeLookup = default_disk_free_bytes,
    force_rebuild: bool = False,
    monotonic: Monotonic | None = None,
) -> DeployResult:
    """Fetch the release's git bundle, materialize its worktree and link pooled dependencies."""
    release_id = announcement.release_id
    recorder = StageRecorder(
        release_id=release_id,
        leg="prepare",
        clock=clock,
        monotonic=monotonic or monotonic_from_clock(clock),
        status_path=layout.deploy_runs_dir / f"{release_id}.json",
    )
    recorder.begin_run()
    staging_dir = layout.deploy_staging_dir / release_id
    shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        with recorder.stage("disk_headroom"):
            ensure_disk_headroom(
                layout,
                min_free_mb=deploy_cfg.min_free_mb,
                keep_releases=deploy_cfg.keep_releases,
                disk_free_bytes=disk_free_bytes,
                active_release_id=release_id,
            )
        kind, outcome = await _prepare(
            staging_dir=staging_dir,
            layout=layout,
            config_path=config_path,
            user_home=user_home,
            deploy_cfg=deploy_cfg,
            announcement=announcement,
            fetch_bundle=fetch_bundle,
            run_subprocess=run_subprocess,
            recorder=recorder,
            force_rebuild=force_rebuild,
        )
    except BaseException:
        recorder.flush()
        raise
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
    recorder.flush(
        extra={
            "cache_hits": list(outcome.cache_hits),
            "bundle_kind": kind,
            "changed_paths_count": outcome.changed_paths_count,
        }
    )
    result = DeployResult(
        release_id=release_id,
        status="staged",
        current_target=str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
        previous_target=str(prev) if (prev := read_symlink_target(layout.previous_link)) else None,
        backup_dir=None,
        message=f"Staged release {release_id} from a {kind} bundle",
    )
    write_deploy_status(
        layout.deploy_runs_dir / f"{release_id}.json",
        result,
        now=clock(),
        extra={
            "commit_sha": announcement.commit_sha,
            "bundle_kind": kind,
            "cache_hits": list(outcome.cache_hits),
            "changed_paths_count": outcome.changed_paths_count,
        },
    )
    return result
