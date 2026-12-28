"""Archive extraction and multi-component release staging for `meiva-root`."""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import RELEASE_RECORD, read_release_record
from base.paths import harness_root
from meiva_meta_harness.host_deploy import (
    RUST_BUILD_MARKER,
    Clock,
    DiskFreeLookup,
    GitSha,
    HostLayout,
    HostUnits,
    Monotonic,
    SubprocessRunner,
    default_disk_free_bytes,
    effective_web_label,
    elapsed_seconds,
    ensure_disk_headroom,
    ensure_rust_builds,
    ensure_shared_node_modules,
    ensure_web_build,
    install_rust_output,
    install_unit_venv,
    install_web_output,
    merge_deploy_status_fields,
    prune_harness_releases,
    prune_stale_staging,
    prune_superseded,
    read_symlink_target,
    record_stage_timings,
    release_distribution,
    render_host_units,
    run_backend_preflight,
    run_harness_preflight,
    safe_extract_tar_gz,
    validate_release_id,
    write_release_entry,
)
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink

from .bridges import (
    discover_bridges,
    prune_bridge_releases,
    referenced_bridge_releases,
    stage_bridge_venv,
)
from .config import RootConfig
from .install import require_restartable_root

_log = logging.getLogger(__name__)
_SHA_ADAPTER: TypeAdapter[str] = TypeAdapter(GitSha)

HarnessStageFn = Callable[[Path, str, RootConfig, SubprocessRunner], Path | None]
WebPoolStageFn = Callable[[Path, RootConfig, SubprocessRunner], None]
RustPoolStageFn = Callable[[Path, RootConfig, SubprocessRunner], bool]
HostStageFn = Callable[[Path, str, str, RootConfig, SubprocessRunner], Path]
BridgeStageFn = Callable[[Path, str, str, RootConfig, SubprocessRunner], tuple[str, ...]]
StagePruneFn = Callable[[RootConfig, HostLayout, str, str, Collection[str]], dict[str, list[str]]]


@dataclass(frozen=True, slots=True)
class StagePruneSummary:
    """Structured outcome of running online stage release cleanup steps."""

    status: str
    removed: dict[str, list[str]]
    errors: dict[str, str]

    def to_json(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "removed": self.removed,
        }
        if self.errors:
            payload["errors"] = self.errors
        return payload


@dataclass(frozen=True, slots=True)
class StageOutcome:
    """Result of staging one release archive across harness, web, host, and bridges."""

    release_id: str
    sha: str
    staged_bridges: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StageSteps:
    """Injectable step implementations used by `stage_release`."""

    stage_harness: HarnessStageFn
    stage_web_pools: WebPoolStageFn
    stage_host: HostStageFn
    stage_bridges: BridgeStageFn
    stage_rust_pools: RustPoolStageFn


def _is_source_root(path: Path) -> bool:
    return (path / RELEASE_RECORD).is_file() or (path / "pyproject.toml").is_file()


def extract_release_archive(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract `archive_path` into `dest_dir` and return the verified source root."""
    safe_extract_tar_gz(archive_path, dest_dir)
    if _is_source_root(dest_dir):
        return dest_dir
    children = [child for child in sorted(dest_dir.iterdir()) if child.is_dir()]
    if len(children) == 1 and _is_source_root(children[0]):
        return children[0]
    raise ValueError("Release archive does not contain pyproject.toml or .meiva-release.json")


def _validate_archive_sha(source_root: Path, expected_sha: str) -> None:
    record = read_release_record(source_root)
    if record is None:
        raise ValueError(f"Release archive is missing {RELEASE_RECORD}")
    if record.commit != expected_sha:
        raise ValueError(f"Release archive commit {record.commit} != {expected_sha}")


def _default_stage_harness(
    source_root: Path,
    sha: str,
    config: RootConfig,
    run: SubprocessRunner,
) -> Path | None:
    if config.meiva_harness_executable is None:
        return None
    root = harness_root(config.meiva_home)
    selected = root / "current" / "bin" / "meiva-harness"
    if config.meiva_harness_executable != selected:
        raise ValueError(f"host.json meiva_harness_executable must be {selected}")
    release = root / "releases" / sha
    candidate = release / "bin" / "meiva-harness"
    created = not candidate.is_file()
    if created:
        release.mkdir(parents=True, mode=0o700, exist_ok=True)
    homes = ProcessHomes(config.user_home, config.host_home, config.meiva_home)
    try:
        if created:
            _ = install_unit_venv(
                source=source_root,
                release_dir=release,
                unit="meiva-harness",
                config=config.deploy,
                homes=homes,
                run=run,
                expected_sha=sha,
            )
            atomic_symlink(candidate, Path("../.venv/bin/meiva-harness"))
        run_harness_preflight(candidate, sha, homes=homes, config=config.deploy, run_subprocess=run)
    except Exception:
        if created:
            shutil.rmtree(release, ignore_errors=True)
        raise
    return release


def _web_enabled(config: RootConfig) -> bool:
    label = effective_web_label(
        config.deploy, node=config.node, agents_dir=config.agents_dir, home=config.host_home
    )
    return label is not None


def _default_stage_web_pools(
    source_root: Path,
    config: RootConfig,
    run: SubprocessRunner,
) -> None:
    if not _web_enabled(config):
        return
    deploy = config.deploy
    if deploy.node_bin is None or deploy.pnpm_bin is None:
        raise ValueError("web deployment requires node_bin and pnpm_bin in deploy config")

    def build_runner(
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.UV_PNPM,
    ) -> tuple[int, str]:
        del operation
        return run(args, env, cwd=cwd, operation=DeployOperation.UV_PNPM)

    _ = ensure_shared_node_modules(
        config.host_home,
        source_root,
        pnpm_bin=deploy.pnpm_bin,
        node_bin=deploy.node_bin,
        pnpm_store_path=deploy.pnpm_store_path,
        extra_path=deploy.extra_path,
        user_home=config.user_home,
        meiva_home=config.meiva_home,
        gateway_port=deploy.browser_port,
        run=build_runner,
    )
    _ = ensure_web_build(
        config.host_home,
        source_root,
        pnpm_bin=deploy.pnpm_bin,
        node_bin=deploy.node_bin,
        extra_path=deploy.extra_path,
        user_home=config.user_home,
        meiva_home=config.meiva_home,
        gateway_port=deploy.browser_port,
        run=build_runner,
    )


def render_release_units(config: RootConfig, release_dir: Path, run: SubprocessRunner) -> HostUnits:
    """The services `release_dir` runs on this host, as it says itself."""
    return render_host_units(
        release_dir,
        homes=ProcessHomes(config.user_home, config.host_home, config.meiva_home),
        path_env=config.deploy.extra_path,
        network=config.deploy.env,
        run_subprocess=run,
    )


def _default_stage_host(
    source_root: Path,
    release_id: str,
    sha: str,
    config: RootConfig,
    run: SubprocessRunner,
) -> Path:
    layout = HostLayout(config.host_home)
    release_dir = layout.releases_dir / release_id
    if release_dir.exists():
        shutil.rmtree(release_dir)
    release_dir.mkdir(parents=True, mode=0o700)
    preflight_home = layout.deploy_staging_dir / f".preflight-{release_id}"
    preflight_home.mkdir(parents=True, exist_ok=True)
    homes = ProcessHomes(config.user_home, config.host_home, config.meiva_home)
    try:
        _ = install_unit_venv(
            source=source_root,
            release_dir=release_dir,
            unit=release_distribution(source_root),
            config=config.deploy,
            homes=homes,
            run=run,
            expected_sha=sha,
        )
        if _web_enabled(config):
            install_web_output(source_root, release_dir)
        if (source_root / RUST_BUILD_MARKER).is_file():
            install_rust_output(source_root, release_dir)
        _ = write_release_entry(release_dir)
        venv_python = release_dir / ".venv" / "bin" / "python"
        run_backend_preflight(
            venv_python=venv_python,
            release_dir=release_dir,
            home=config.host_home,
            config_path=config.config_path,
            user_home=config.user_home,
            meiva_home=preflight_home,
            path_env=config.deploy.extra_path,
            run_subprocess=run,
            network=config.deploy.env,
        )
        _ = render_release_units(config, release_dir, run)
    except Exception:
        shutil.rmtree(release_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(preflight_home, ignore_errors=True)
    return release_dir


def _default_stage_bridges(
    source_root: Path,
    release_id: str,
    sha: str,
    config: RootConfig,
    run: SubprocessRunner,
) -> tuple[str, ...]:
    bridges = discover_bridges(config.agents_dir).units
    if not bridges:
        return ()
    _ = stage_bridge_venv(
        source=source_root,
        release_id=release_id,
        sha=sha,
        config=config,
        run=run,
    )
    return tuple(unit.label for unit in bridges)


def _default_stage_rust_pools(
    source_root: Path,
    config: RootConfig,
    run: SubprocessRunner,
) -> bool:
    result = ensure_rust_builds(
        config.host_home,
        source_root,
        user_home=config.user_home,
        extra_path=config.deploy.extra_path,
        meiva_home=config.meiva_home,
        run=run,
    )
    return result.built


def default_stage_steps() -> StageSteps:
    """Production staging step wiring reusing `host_deploy` builders."""
    return StageSteps(
        stage_harness=_default_stage_harness,
        stage_web_pools=_default_stage_web_pools,
        stage_host=_default_stage_host,
        stage_bridges=_default_stage_bridges,
        stage_rust_pools=_default_stage_rust_pools,
    )


def _check_not_selected(layout: HostLayout, release_id: str) -> None:
    target = (layout.releases_dir / release_id).resolve()
    for link in (layout.current_link, layout.previous_link):
        selected = read_symlink_target(link)
        if selected is not None and selected.resolve() == target:
            raise ValueError(f"Cannot restage selected release: {release_id}")


def _mark_elapsed(
    timings: dict[str, float],
    key: str,
    start: float | None,
    monotonic: Monotonic | None,
) -> None:
    if start is not None and monotonic is not None:
        timings[key] = elapsed_seconds(start, monotonic())


def _run_stage_steps(
    *,
    source_root: Path,
    validated_id: str,
    validated_sha: str,
    include_bridges: bool,
    config: RootConfig,
    run_subprocess: SubprocessRunner,
    active_steps: StageSteps,
    monotonic: Monotonic | None,
    stage_timings: dict[str, float],
) -> tuple[str, ...]:
    t_harness = monotonic() if monotonic is not None else None
    harness_path = active_steps.stage_harness(source_root, validated_sha, config, run_subprocess)
    if harness_path is not None:
        _mark_elapsed(stage_timings, "harness_s", t_harness, monotonic)

    t_web = monotonic() if monotonic is not None else None
    active_steps.stage_web_pools(source_root, config, run_subprocess)
    if _web_enabled(config):
        _mark_elapsed(stage_timings, "web_pools_s", t_web, monotonic)

    t_rust = monotonic() if monotonic is not None else None
    built_rust = active_steps.stage_rust_pools(source_root, config, run_subprocess)
    if built_rust:
        _mark_elapsed(stage_timings, "rust_build_s", t_rust, monotonic)

    t_host = monotonic() if monotonic is not None else None
    _ = active_steps.stage_host(source_root, validated_id, validated_sha, config, run_subprocess)
    _mark_elapsed(stage_timings, "host_s", t_host, monotonic)

    staged_bridges: tuple[str, ...] = ()
    if include_bridges:
        t_bridges = monotonic() if monotonic is not None else None
        staged_bridges = active_steps.stage_bridges(
            source_root, validated_id, validated_sha, config, run_subprocess
        )
        if staged_bridges:
            _mark_elapsed(stage_timings, "bridges_s", t_bridges, monotonic)
    return staged_bridges


def _link_name(link: Path) -> str | None:
    target = read_symlink_target(link)
    return None if target is None else target.name


def run_default_prune_steps(
    *,
    config: RootConfig,
    layout: HostLayout,
    release_id: str,
    sha: str,
    keep_staging: Collection[str],
) -> StagePruneSummary:
    """Run all online stage cleanup steps with per-step error isolation."""
    keep = config.deploy.keep_releases
    removed: dict[str, list[str]] = {}
    errors: dict[str, str] = {}

    def run_step(step: str, action: Callable[[], dict[str, list[str]]]) -> None:
        try:
            removed.update(action())
        except Exception as exc:
            errors[step] = str(exc)
            _log.warning(
                "Stage prune step %s failed for %s",
                step,
                release_id,
                exc_info=True,
            )

    run_step(
        "releases",
        lambda: prune_superseded(keep, layout, protected_releases={release_id}),
    )

    def _prune_bridges() -> dict[str, list[str]]:
        protected = {
            name
            for name in (
                _link_name(layout.current_link),
                _link_name(layout.previous_link),
                release_id,
            )
            if name is not None
        }
        protected |= referenced_bridge_releases(config.meiva_home, config.agents_dir)
        return {
            "bridges": list(
                prune_bridge_releases(config.meiva_home, protected_names=protected, keep=keep)
            )
        }

    run_step("bridges", _prune_bridges)
    run_step(
        "harness",
        lambda: {
            "harness": prune_harness_releases(
                config.meiva_home,
                layout=layout,
                keep_releases=keep,
                protected_shas={sha},
            )
        },
    )
    run_step(
        "staging",
        lambda: {"staging": prune_stale_staging(layout, keep=keep_staging)},
    )
    return StagePruneSummary(
        status="failed" if errors else "ok",
        removed=removed,
        errors=errors,
    )


def _run_stage_prune(
    prune: StagePruneFn | None,
    *,
    config: RootConfig,
    layout: HostLayout,
    release_id: str,
    sha: str,
    keep_staging: Collection[str],
) -> StagePruneSummary:
    if prune is None:
        return run_default_prune_steps(
            config=config,
            layout=layout,
            release_id=release_id,
            sha=sha,
            keep_staging=keep_staging,
        )
    try:
        removed = prune(config, layout, release_id, sha, keep_staging)
    except Exception as exc:
        _log.warning("Stage prune failed for %s", release_id, exc_info=True)
        return StagePruneSummary(status="failed", removed={}, errors={"prune": str(exc)})
    return StagePruneSummary(status="ok", removed=dict(removed), errors={})


def _record_stage_outcome(
    *,
    status_path: Path,
    release_id: str,
    sha: str,
    prune_summary: StagePruneSummary,
    stage_timings: dict[str, float],
    t_total: float | None,
    monotonic: Monotonic | None,
    clock: Clock | None,
) -> None:
    prune_fields: dict[str, object] = {
        "prune_pending": False,
        "prune": prune_summary.to_json(),
    }
    if t_total is not None and monotonic is not None and clock is not None:
        stage_timings["total_s"] = elapsed_seconds(t_total, monotonic())
        record_stage_timings(
            status_path,
            release_id=release_id,
            sha=sha,
            stage_timings=stage_timings,
            now=clock(),
            extra=prune_fields,
        )
        _log.info(
            "stage_release complete release_id=%s sha=%s stage_timings=%s prune_status=%s",
            release_id,
            sha[:10],
            json.dumps(stage_timings, sort_keys=True),
            prune_summary.status,
        )
    else:
        merge_deploy_status_fields(
            status_path,
            {"release_id": release_id, "commit_sha": sha, **prune_fields},
        )


def stage_release(
    *,
    archive_path: Path,
    release_id: str,
    sha: str,
    include_bridges: bool,
    config: RootConfig,
    run_subprocess: SubprocessRunner,
    steps: StageSteps | None = None,
    disk_free_bytes: DiskFreeLookup = default_disk_free_bytes,
    prune: StagePruneFn | None = None,
    monotonic: Monotonic | None = None,
    clock: Clock | None = None,
) -> StageOutcome:
    """Extract and stage a release archive; prune online before exit; remove extracted tree."""
    validated_id = validate_release_id(release_id)
    validated_sha = _SHA_ADAPTER.validate_python(sha)
    layout = HostLayout(config.host_home)
    _check_not_selected(layout, validated_id)
    # The uploaded archive sits in the staging directory the cleanup empties.
    ensure_disk_headroom(
        layout,
        min_free_mb=config.deploy.min_free_mb,
        disk_free_bytes=disk_free_bytes,
        keep=archive_path.name,
    )
    active_steps = default_stage_steps() if steps is None else steps
    extract_dir = layout.deploy_staging_dir / f"root-stage-{validated_id}"
    shutil.rmtree(extract_dir, ignore_errors=True)
    extract_dir.mkdir(parents=True, exist_ok=True)
    t_total = monotonic() if monotonic is not None else None
    stage_timings: dict[str, float] = {}
    try:
        t_extract = monotonic() if monotonic is not None else None
        source_root = extract_release_archive(archive_path, extract_dir)
        _mark_elapsed(stage_timings, "extract_s", t_extract, monotonic)
        _validate_archive_sha(source_root, validated_sha)
        require_restartable_root(config, source_root)
        staged_bridges = _run_stage_steps(
            source_root=source_root,
            validated_id=validated_id,
            validated_sha=validated_sha,
            include_bridges=include_bridges,
            config=config,
            run_subprocess=run_subprocess,
            active_steps=active_steps,
            monotonic=monotonic,
            stage_timings=stage_timings,
        )
        t_prune = monotonic() if monotonic is not None else None
        prune_summary = _run_stage_prune(
            prune,
            config=config,
            layout=layout,
            release_id=validated_id,
            sha=validated_sha,
            keep_staging=(archive_path.name, extract_dir.name),
        )
        _mark_elapsed(stage_timings, "prune_s", t_prune, monotonic)
        _record_stage_outcome(
            status_path=layout.deploy_runs_dir / f"{validated_id}.json",
            release_id=validated_id,
            sha=validated_sha,
            prune_summary=prune_summary,
            stage_timings=stage_timings,
            t_total=t_total,
            monotonic=monotonic,
            clock=clock,
        )
        return StageOutcome(
            release_id=validated_id,
            sha=validated_sha,
            staged_bridges=staged_bridges,
        )
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)


__all__ = [
    "BridgeStageFn",
    "HarnessStageFn",
    "HostStageFn",
    "RustPoolStageFn",
    "StageOutcome",
    "StagePruneFn",
    "StagePruneSummary",
    "StageSteps",
    "WebPoolStageFn",
    "default_stage_steps",
    "extract_release_archive",
    "render_release_units",
    "run_default_prune_steps",
    "stage_release",
]
