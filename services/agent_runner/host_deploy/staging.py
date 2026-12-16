from __future__ import annotations

import asyncio
import hashlib
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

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
from .release_build import WebStageOutcome, stage_backend_bundle, stage_web_bundle
from .wire import ComponentName, ReleaseAnnouncement, SignedDeployAction

BundleFetcher = Callable[[ComponentName, Path], Awaitable[None]]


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
        _ = prune_releases(
            layout.web_releases_dir,
            current_link=layout.web_current_link,
            previous_link=layout.web_previous_link,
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
    part_path = dest_tar.with_suffix(".tar.gz.part")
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


async def _prepare_component(
    component: ComponentName,
    *,
    staging_dir: Path,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    announcement: ReleaseAnnouncement,
    fetch_bundle: BundleFetcher,
    clock: Clock,
    run_subprocess: SubprocessRunner,
    recorder: StageRecorder,
    force_rebuild: bool,
) -> WebStageOutcome | None:
    tar_dest = staging_dir / f"{component}.tar.gz"
    with recorder.stage("bundle_fetch", component=component) as meta:
        await fetch_bundle(component, tar_dest)
        if tar_dest.is_file():
            meta["bytes"] = tar_dest.stat().st_size
    extract_dir = staging_dir / f"{component}-extract"
    if component == "backend":
        _ = await asyncio.to_thread(
            stage_backend_bundle,
            layout=layout,
            config_path=config_path,
            user_home=user_home,
            deploy_cfg=deploy_cfg,
            tar_path=tar_dest,
            extract_dir=extract_dir,
            announcement=announcement,
            run_subprocess=run_subprocess,
            clock=clock,
            recorder=recorder,
        )
        return None
    return await asyncio.to_thread(
        stage_web_bundle,
        layout=layout,
        user_home=user_home,
        deploy_cfg=deploy_cfg,
        tar_path=tar_dest,
        extract_dir=extract_dir,
        announcement=announcement,
        run_subprocess=run_subprocess,
        recorder=recorder,
        force_rebuild=force_rebuild,
    )


async def _run_prepare_legs(
    *,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    announcement: ReleaseAnnouncement,
    fetch_bundle: BundleFetcher,
    clock: Clock,
    run_subprocess: SubprocessRunner,
    disk_free_bytes: DiskFreeLookup,
    recorder: StageRecorder,
    force_rebuild: bool,
) -> list[WebStageOutcome | BaseException | None]:
    release_id = announcement.release_id
    staging_dir = layout.deploy_staging_dir / release_id
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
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
        # Every component runs to completion before staging_dir is removed, so a failing leg
        # never leaves a sibling thread writing into a deleted tree.
        return list(
            await asyncio.gather(
                *(
                    _prepare_component(
                        component,
                        staging_dir=staging_dir,
                        layout=layout,
                        config_path=config_path,
                        user_home=user_home,
                        deploy_cfg=deploy_cfg,
                        announcement=announcement,
                        fetch_bundle=fetch_bundle,
                        clock=clock,
                        run_subprocess=run_subprocess,
                        recorder=recorder,
                        force_rebuild=force_rebuild,
                    )
                    for component in announcement.components
                ),
                return_exceptions=True,
            )
        )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _record_staged(
    layout: HostLayout,
    announcement: ReleaseAnnouncement,
    outcomes: list[WebStageOutcome | BaseException | None],
    recorder: StageRecorder,
    clock: Clock,
) -> DeployResult:
    web_outcome = next((o for o in outcomes if isinstance(o, WebStageOutcome)), None)
    web_unchanged = web_outcome is not None and web_outcome.unchanged
    recorder.flush(
        extra={
            "cache_hits": ["web"] if web_unchanged else [],
            "skipped_components": ["web"] if web_unchanged else [],
            "web_unchanged": web_unchanged,
        }
    )
    result = DeployResult(
        release_id=announcement.release_id,
        status="staged",
        current_target=str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
        previous_target=str(prev) if (prev := read_symlink_target(layout.previous_link)) else None,
        backup_dir=None,
        message=(
            f"Staged {', '.join(announcement.components)} for release {announcement.release_id}"
        ),
    )
    write_deploy_status(
        layout.deploy_runs_dir / f"{announcement.release_id}.json",
        result,
        now=clock(),
        extra={
            "commit_sha": announcement.commit_sha,
            "components": list(announcement.components),
        },
    )
    return result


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
    """Fetch and build every announced component, backend and web legs running concurrently."""
    recorder = StageRecorder(
        release_id=announcement.release_id,
        leg="prepare",
        clock=clock,
        monotonic=monotonic or monotonic_from_clock(clock),
        status_path=layout.deploy_runs_dir / f"{announcement.release_id}.json",
    )
    recorder.begin_run()
    try:
        outcomes = await _run_prepare_legs(
            layout=layout,
            config_path=config_path,
            user_home=user_home,
            deploy_cfg=deploy_cfg,
            announcement=announcement,
            fetch_bundle=fetch_bundle,
            clock=clock,
            run_subprocess=run_subprocess,
            disk_free_bytes=disk_free_bytes,
            recorder=recorder,
            force_rebuild=force_rebuild,
        )
    except BaseException:
        recorder.flush()
        raise
    failure = next((o for o in outcomes if isinstance(o, BaseException)), None)
    if failure is not None:
        recorder.flush()
        raise failure
    return _record_staged(layout, announcement, outcomes, recorder, clock)
