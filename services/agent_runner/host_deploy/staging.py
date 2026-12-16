from __future__ import annotations

import asyncio
import hashlib
import shutil
from collections.abc import Awaitable, Callable
from datetime import UTC
from pathlib import Path

import httpx

from base.daemon.http_transport import STREAM_CHUNK_BYTES
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord, read_release_record

from .config import LocalDeployConfig
from .contracts import (
    Clock,
    DeployResult,
    DiskFreeLookup,
    HostLayout,
    SubprocessRunner,
)
from .fs_ops import (
    default_disk_free_bytes,
    default_run_subprocess,
    prune_backups,
    prune_releases,
    read_symlink_target,
    safe_extract_tar_gz,
    write_deploy_status,
    write_text_atomic,
)
from .node_deploy import run_backend_preflight
from .web_deploy import validate_web_release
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


def _build_backend_release(
    *,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    tar_path: Path,
    extract_dir: Path,
    release_dir: Path,
    announcement: ReleaseAnnouncement,
    run_subprocess: SubprocessRunner,
    clock: Clock,
) -> None:
    source_dir = release_dir / "source"
    safe_extract_tar_gz(tar_path, extract_dir)
    if not (
        extract_dir / "services" / "agent_runner" / "agent_host" / "invocation" / "host_runtime"
    ).is_dir():
        raise FileNotFoundError(f"Invalid backend bundle source tree in {tar_path}")
    _ = shutil.move(str(extract_dir), str(source_dir))

    record = read_release_record(source_dir)
    if record is None:
        committed_at = clock().astimezone(UTC).isoformat()
        fallback = ReleaseRecord(
            commit=announcement.commit_sha,
            code_version=1,
            committed_at=committed_at,
        )
        write_text_atomic(source_dir / RELEASE_RECORD, fallback.to_json())
    elif record.commit != announcement.commit_sha:
        raise ValueError(
            f"Bundle .meiva-release.json commit {record.commit} != {announcement.commit_sha}"
        )

    sync_env: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": deploy_cfg.extra_path,
    }
    if deploy_cfg.uv_cache_dir is not None:
        sync_env["UV_CACHE_DIR"] = str(deploy_cfg.uv_cache_dir)
    code, output = run_subprocess(
        [
            str(deploy_cfg.uv_bin),
            "--directory",
            str(source_dir),
            "sync",
            "--frozen",
            "--no-dev",
            "--python",
            str(deploy_cfg.python_bin),
        ],
        sync_env,
        cwd=source_dir,
    )
    if code != 0:
        raise RuntimeError(f"uv sync failed (exit={code}): {output.strip()}")

    venv_link = release_dir / ".venv"
    venv_python = source_dir / ".venv" / "bin" / "python"
    if not venv_python.exists():
        raise FileNotFoundError(f"Expected synced python not found: {venv_python}")
    venv_link.symlink_to(Path("source") / ".venv")

    tmp_meiva_home = layout.deploy_staging_dir / f".preflight-{release_dir.name}"
    tmp_meiva_home.mkdir(parents=True, exist_ok=True)
    try:
        run_backend_preflight(
            venv_python=venv_python,
            source_root=source_dir,
            home=layout.host_home,
            config_path=config_path,
            user_home=user_home,
            meiva_home=tmp_meiva_home,
            path_env=deploy_cfg.extra_path,
            run_subprocess=run_subprocess,
        )
    finally:
        shutil.rmtree(tmp_meiva_home, ignore_errors=True)


def _stage_backend_bundle(
    *,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    tar_path: Path,
    extract_dir: Path,
    announcement: ReleaseAnnouncement,
    run_subprocess: SubprocessRunner,
    clock: Clock,
) -> Path:
    release_dir = layout.releases_dir / announcement.release_id
    if release_dir.exists():
        shutil.rmtree(release_dir)
    release_dir.mkdir(parents=True, exist_ok=True)
    try:
        _build_backend_release(
            layout=layout,
            config_path=config_path,
            user_home=user_home,
            deploy_cfg=deploy_cfg,
            tar_path=tar_path,
            extract_dir=extract_dir,
            release_dir=release_dir,
            announcement=announcement,
            run_subprocess=run_subprocess,
            clock=clock,
        )
    except Exception:
        shutil.rmtree(release_dir, ignore_errors=True)
        raise
    return release_dir


def _build_web_release(
    *,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    tar_path: Path,
    extract_dir: Path,
    web_release_dir: Path,
    run_subprocess: SubprocessRunner,
) -> None:
    if deploy_cfg.node_bin is None or deploy_cfg.pnpm_bin is None:
        raise ValueError("web deployment requires node_bin and pnpm_bin in deploy config")
    safe_extract_tar_gz(tar_path, extract_dir)
    nested = extract_dir / "ui" / "web"
    root_dir = nested if nested.is_dir() else extract_dir
    _ = shutil.move(str(root_dir), str(web_release_dir))

    path_parts = [
        str(deploy_cfg.node_bin.parent),
        str(deploy_cfg.pnpm_bin.parent),
        deploy_cfg.extra_path,
    ]
    web_env: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": ":".join(path_parts),
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        "MEIVA_NODE_CHAT": "1",
        "MEIVA_NODE_GATEWAY_URL": f"http://127.0.0.1:{deploy_cfg.browser_port}",
    }
    install_cmd = [
        str(deploy_cfg.pnpm_bin),
        "--dir",
        str(web_release_dir),
        "install",
        "--frozen-lockfile",
    ]
    if deploy_cfg.pnpm_store_path is not None:
        install_cmd.extend(["--store-dir", str(deploy_cfg.pnpm_store_path)])
    code, output = run_subprocess(install_cmd, web_env, cwd=web_release_dir)
    if code != 0:
        raise RuntimeError(f"pnpm install failed (exit={code}): {output.strip()}")

    build_cmd = [str(deploy_cfg.pnpm_bin), "--dir", str(web_release_dir), "build"]
    build_code, build_out = run_subprocess(build_cmd, web_env, cwd=web_release_dir)
    if build_code != 0:
        raise RuntimeError(f"pnpm build failed (exit={build_code}): {build_out.strip()}")

    _ = validate_web_release(web_release_dir)


def _stage_web_bundle(
    *,
    layout: HostLayout,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    tar_path: Path,
    extract_dir: Path,
    announcement: ReleaseAnnouncement,
    run_subprocess: SubprocessRunner,
) -> Path:
    web_release_dir = layout.web_releases_dir / announcement.release_id
    if web_release_dir.exists():
        shutil.rmtree(web_release_dir)
    web_release_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        _build_web_release(
            user_home=user_home,
            deploy_cfg=deploy_cfg,
            tar_path=tar_path,
            extract_dir=extract_dir,
            web_release_dir=web_release_dir,
            run_subprocess=run_subprocess,
        )
    except Exception:
        shutil.rmtree(web_release_dir, ignore_errors=True)
        raise
    return web_release_dir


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
) -> DeployResult:
    release_id = announcement.release_id
    staging_dir = layout.deploy_staging_dir / release_id
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        ensure_disk_headroom(
            layout,
            min_free_mb=deploy_cfg.min_free_mb,
            keep_releases=deploy_cfg.keep_releases,
            disk_free_bytes=disk_free_bytes,
            active_release_id=release_id,
        )
        for component in announcement.components:
            tar_dest = staging_dir / f"{component}.tar.gz"
            await fetch_bundle(component, tar_dest)
            extract_dir = staging_dir / f"{component}-extract"
            if component == "backend":
                _ = await asyncio.to_thread(
                    _stage_backend_bundle,
                    layout=layout,
                    config_path=config_path,
                    user_home=user_home,
                    deploy_cfg=deploy_cfg,
                    tar_path=tar_dest,
                    extract_dir=extract_dir,
                    announcement=announcement,
                    run_subprocess=run_subprocess,
                    clock=clock,
                )
            else:
                _ = await asyncio.to_thread(
                    _stage_web_bundle,
                    layout=layout,
                    user_home=user_home,
                    deploy_cfg=deploy_cfg,
                    tar_path=tar_dest,
                    extract_dir=extract_dir,
                    announcement=announcement,
                    run_subprocess=run_subprocess,
                )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    result = DeployResult(
        release_id=release_id,
        status="staged",
        current_target=str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
        previous_target=str(prev) if (prev := read_symlink_target(layout.previous_link)) else None,
        backup_dir=None,
        message=f"Staged {', '.join(announcement.components)} for release {release_id}",
    )
    write_deploy_status(
        layout.deploy_runs_dir / f"{release_id}.json",
        result,
        now=clock(),
        extra={
            "commit_sha": announcement.commit_sha,
            "components": list(announcement.components),
        },
    )
    return result
