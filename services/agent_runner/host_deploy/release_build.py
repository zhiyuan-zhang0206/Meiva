"""Build one staged release (backend venv or web bundle) from a fetched component tarball."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path

from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord, read_release_record

from .config import LocalDeployConfig
from .contracts import Clock, HostLayout, SubprocessRunner
from .deploy_inputs import (
    INPUT_MARKER,
    backend_lock_digest,
    read_input_marker,
    web_build_digest,
    write_input_marker,
)
from .deploy_timings import StageRecorder
from .fs_ops import read_symlink_target, safe_extract_tar_gz, write_text_atomic
from .node_deploy import run_backend_preflight
from .web_deploy import validate_web_release
from .wire import ReleaseAnnouncement

_WEB_DIGEST_KEY = "web_build"
_BACKEND_DIGEST_KEY = "backend_lock"


@dataclass(frozen=True, slots=True)
class WebStageOutcome:
    """``unchanged`` means the active web release already holds this build; nothing was staged."""

    unchanged: bool
    reused_release: str | None
    digest: str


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
    recorder: StageRecorder,
) -> None:
    source_dir = release_dir / "source"
    with recorder.stage("extract", component="backend"):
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

    lock_digest = backend_lock_digest(source_dir)
    active = read_symlink_target(layout.current_link)
    lock_unchanged = (
        lock_digest is not None
        and active is not None
        and read_input_marker(active).get(_BACKEND_DIGEST_KEY) == lock_digest
    )
    sync_env: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": deploy_cfg.extra_path,
    }
    if deploy_cfg.uv_cache_dir is not None:
        sync_env["UV_CACHE_DIR"] = str(deploy_cfg.uv_cache_dir)
    with recorder.stage("uv_sync", component="backend", lock_unchanged=lock_unchanged):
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
        with recorder.stage("preflight", component="backend"):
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
    if lock_digest is not None:
        write_input_marker(release_dir, {_BACKEND_DIGEST_KEY: lock_digest})


def stage_backend_bundle(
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
    recorder: StageRecorder,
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
            recorder=recorder,
        )
    except Exception:
        shutil.rmtree(release_dir, ignore_errors=True)
        raise
    return release_dir


def _reusable_active_web(layout: HostLayout, digest: str) -> Path | None:
    """The active web release dir when it was built from exactly ``digest`` and still validates."""
    active = read_symlink_target(layout.web_current_link)
    if active is None or read_input_marker(active).get(_WEB_DIGEST_KEY) != digest:
        return None
    try:
        _ = validate_web_release(active)
    except (OSError, ValueError):
        return None
    return active


def _build_web_release(
    *,
    layout: HostLayout,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    tar_path: Path,
    extract_dir: Path,
    web_release_dir: Path,
    run_subprocess: SubprocessRunner,
    recorder: StageRecorder,
    force_rebuild: bool,
) -> WebStageOutcome:
    if deploy_cfg.node_bin is None or deploy_cfg.pnpm_bin is None:
        raise ValueError("web deployment requires node_bin and pnpm_bin in deploy config")
    with recorder.stage("extract", component="web"):
        safe_extract_tar_gz(tar_path, extract_dir)
    nested = extract_dir / "ui" / "web"
    root_dir = nested if nested.is_dir() else extract_dir

    env_key = f"{deploy_cfg.node_bin}|{deploy_cfg.pnpm_bin}|{deploy_cfg.browser_port}"
    with recorder.stage("input_digest", component="web"):
        digest = web_build_digest(root_dir, build_env_key=env_key)
    reusable = None if force_rebuild else _reusable_active_web(layout, digest)
    if reusable is not None:
        with recorder.stage("web_validate", component="web") as meta:
            meta["status"] = "skipped"
            meta["cache_hit"] = True
            meta["reused_release"] = reusable.name
        return WebStageOutcome(unchanged=True, reused_release=reusable.name, digest=digest)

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
        "--prefer-offline",
    ]
    if deploy_cfg.pnpm_store_path is not None:
        install_cmd.extend(["--store-dir", str(deploy_cfg.pnpm_store_path)])
    with recorder.stage("pnpm_install", component="web", cache_hit=False):
        code, output = run_subprocess(install_cmd, web_env, cwd=web_release_dir)
        if code != 0:
            raise RuntimeError(f"pnpm install failed (exit={code}): {output.strip()}")

    build_cmd = [str(deploy_cfg.pnpm_bin), "--dir", str(web_release_dir), "build"]
    with recorder.stage("pnpm_build", component="web", cache_hit=False):
        build_code, build_out = run_subprocess(build_cmd, web_env, cwd=web_release_dir)
        if build_code != 0:
            raise RuntimeError(f"pnpm build failed (exit={build_code}): {build_out.strip()}")

    with recorder.stage("web_validate", component="web"):
        _ = validate_web_release(web_release_dir)
    write_input_marker(web_release_dir, {_WEB_DIGEST_KEY: digest})
    return WebStageOutcome(unchanged=False, reused_release=None, digest=digest)


def stage_web_bundle(
    *,
    layout: HostLayout,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    tar_path: Path,
    extract_dir: Path,
    announcement: ReleaseAnnouncement,
    run_subprocess: SubprocessRunner,
    recorder: StageRecorder,
    force_rebuild: bool = False,
) -> WebStageOutcome:
    web_release_dir = layout.web_releases_dir / announcement.release_id
    if web_release_dir.exists():
        shutil.rmtree(web_release_dir)
    web_release_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _build_web_release(
            layout=layout,
            user_home=user_home,
            deploy_cfg=deploy_cfg,
            tar_path=tar_path,
            extract_dir=extract_dir,
            web_release_dir=web_release_dir,
            run_subprocess=run_subprocess,
            recorder=recorder,
            force_rebuild=force_rebuild,
        )
    except Exception:
        shutil.rmtree(web_release_dir, ignore_errors=True)
        raise


__all__ = ["INPUT_MARKER", "WebStageOutcome", "stage_backend_bundle", "stage_web_bundle"]
