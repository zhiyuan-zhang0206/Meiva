"""Release building for host process releases and the reserved immutable OCI release-mode stub."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import read_release_record

from .config import LocalDeployConfig
from .contracts import HostLayout, SubprocessRunner
from .deploy_timings import StageRecorder
from .git_store import (
    fetch_and_materialize_worktree,
    release_ref,
    remove_release_worktree,
)
from .meiva_entry import write_release_entry
from .node_deploy import host_plist_path, run_backend_preflight, run_host_preflight
from .shared_pools import ensure_shared_node_modules, ensure_shared_venv, ensure_web_build
from .wire import ReleaseAnnouncement

OCI_RELEASE_NOT_IMPLEMENTED = "immutable Docker OCI image releases are not implemented yet"


@dataclass(frozen=True, slots=True)
class BuildOutcome:
    release_dir: Path
    cache_hits: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImmutableOciRelease:
    """Reserved immutable Docker OCI release mode: the image is the release.

    No release-build or activation call site supports this mode yet; selecting it fails loudly
    instead of exposing speculative operations.
    """

    def __post_init__(self) -> None:
        raise NotImplementedError(OCI_RELEASE_NOT_IMPLEMENTED)


def base_release_available(
    layout: HostLayout, announcement: ReleaseAnnouncement, run: SubprocessRunner
) -> bool:
    """True when the announced delta bundle can apply on top of a base already in `deploy.git`."""
    base = announcement.base_release_id
    if base is None or announcement.delta_bundle_sha256 is None:
        return False
    repo = layout.host_home / "deploy.git"
    if not (repo / "HEAD").is_file():
        return False
    rc, _out = run(
        ["git", "--git-dir", str(repo), "rev-parse", "--verify", "-q", release_ref(base)],
        None,
        operation=DeployOperation.GIT,
    )
    return rc == 0


def build_release(
    *,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    bundle_path: Path,
    announcement: ReleaseAnnouncement,
    run_subprocess: SubprocessRunner,
    recorder: StageRecorder,
    force_rebuild: bool,
) -> BuildOutcome:
    release_id = announcement.release_id
    release_dir = layout.releases_dir / release_id
    if release_dir.exists():
        remove_release_worktree(layout.host_home, release_id, run_subprocess)
    try:
        return _build(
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
    except Exception:
        remove_release_worktree(layout.host_home, release_id, run_subprocess)
        raise


def _build(
    *,
    layout: HostLayout,
    config_path: Path,
    user_home: Path,
    deploy_cfg: LocalDeployConfig,
    bundle_path: Path,
    announcement: ReleaseAnnouncement,
    run_subprocess: SubprocessRunner,
    recorder: StageRecorder,
    force_rebuild: bool,
) -> BuildOutcome:
    release_id = announcement.release_id
    with recorder.stage("worktree_materialize"):
        release_dir = fetch_and_materialize_worktree(
            layout.host_home,
            bundle_path=bundle_path,
            release_id=release_id,
            run=run_subprocess,
        )
        record = read_release_record(release_dir)
        if record is None or record.commit != announcement.commit_sha:
            found = "missing" if record is None else record.commit
            raise ValueError(
                f"Release .meiva-release.json commit {found} != {announcement.commit_sha}"
            )

    build_runner = partial(run_subprocess, operation=DeployOperation.UV_PNPM)
    cache_hits: list[str] = []
    with recorder.stage("uv_sync") as meta:
        hit = ensure_shared_venv(
            layout.host_home,
            release_dir,
            python_bin=deploy_cfg.python_bin,
            run=build_runner,
            uv_bin=deploy_cfg.uv_bin,
            extra_path=deploy_cfg.extra_path,
            uv_cache_dir=deploy_cfg.uv_cache_dir,
            user_home=user_home,
        )
        meta["cache_hit"] = hit
    if hit:
        cache_hits.append("venv")

    _ = write_release_entry(release_dir)

    tmp_meiva_home = layout.deploy_staging_dir / f".preflight-{release_id}"
    tmp_meiva_home.mkdir(parents=True, exist_ok=True)
    try:
        with recorder.stage("preflight"):
            run_backend_preflight(
                venv_python=release_dir / ".venv" / "bin" / "python",
                source_root=release_dir,
                home=layout.host_home,
                config_path=config_path,
                user_home=user_home,
                meiva_home=tmp_meiva_home,
                path_env=deploy_cfg.extra_path,
                network=deploy_cfg.env,
                run_subprocess=run_subprocess,
            )
        with recorder.stage("host_preflight"):
            run_host_preflight(
                venv_python=release_dir / ".venv" / "bin" / "python",
                release_dir=release_dir,
                home=layout.host_home,
                user_home=user_home,
                meiva_home=tmp_meiva_home,
                out=host_plist_path(layout, release_id),
                path_env=deploy_cfg.extra_path,
                network=deploy_cfg.env,
                run_subprocess=run_subprocess,
            )
    finally:
        shutil.rmtree(tmp_meiva_home, ignore_errors=True)

    with recorder.stage("bytecode"):
        # A fresh tree has no bytecode; compiling while the old release serves keeps the new
        # host's first start (and so its health wait) short.
        rc, output = run_subprocess(
            [
                "nice",
                "-n",
                "10",
                str(release_dir / ".venv" / "bin" / "python"),
                "-m",
                "compileall",
                "-q",
                "-j",
                "2",
                "-x",
                r"/(\.venv|node_modules|tests?)/",
                ".",
            ],
            {"PATH": deploy_cfg.extra_path},
            cwd=release_dir,
        )
        if rc != 0:
            raise RuntimeError(f"bytecode compile failed (rc={rc}): {output.strip()[-400:]}")

    if deploy_cfg.web_label is not None:
        if deploy_cfg.node_bin is None or deploy_cfg.pnpm_bin is None:
            raise ValueError("web deployment requires node_bin and pnpm_bin in deploy config")
        pnpm_bin, node_bin = deploy_cfg.pnpm_bin, deploy_cfg.node_bin
        meiva_home = deploy_cfg.meiva_home_for(user_home=user_home.resolve())
        with recorder.stage("pnpm_install") as meta:
            hit = ensure_shared_node_modules(
                layout.host_home,
                release_dir,
                run=build_runner,
                pnpm_bin=pnpm_bin,
                node_bin=node_bin,
                pnpm_store_path=deploy_cfg.pnpm_store_path,
                extra_path=deploy_cfg.extra_path,
                user_home=user_home,
                meiva_home=meiva_home,
                gateway_port=deploy_cfg.browser_port,
            )
            meta["cache_hit"] = hit
        if hit:
            cache_hits.append("node_modules")
        with recorder.stage("pnpm_build", force_rebuild=force_rebuild) as meta:
            hit = ensure_web_build(
                layout.host_home,
                release_dir,
                run=build_runner,
                force_rebuild=force_rebuild,
                pnpm_bin=pnpm_bin,
                node_bin=node_bin,
                extra_path=deploy_cfg.extra_path,
                user_home=user_home,
                meiva_home=meiva_home,
                gateway_port=deploy_cfg.browser_port,
                single_origin=deploy_cfg.single_origin,
            )
            meta["cache_hit"] = hit
        if hit:
            cache_hits.append("web_build")

    return BuildOutcome(release_dir, tuple(cache_hits))


__all__ = [
    "OCI_RELEASE_NOT_IMPLEMENTED",
    "BuildOutcome",
    "ImmutableOciRelease",
    "base_release_available",
    "build_release",
]
