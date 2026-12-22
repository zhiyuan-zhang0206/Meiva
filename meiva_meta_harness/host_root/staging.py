"""Archive extraction and multi-component release staging for `meiva-root`."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import RELEASE_RECORD, read_release_record
from base.paths import harness_root
from meiva.support.credentials import read_host_credentials
from meiva_meta_harness.host_deploy import (
    DiskFreeLookup,
    GitSha,
    HostLayout,
    SubprocessRunner,
    default_disk_free_bytes,
    ensure_disk_headroom,
    ensure_shared_node_modules,
    ensure_web_build,
    host_plist_path,
    install_unit_venv,
    install_web_output,
    make_unit_context,
    memory_indexer_command,
    memory_indexer_environment,
    read_symlink_target,
    render_memory_indexer,
    run_backend_preflight,
    run_host_preflight,
    safe_extract_tar_gz,
    validate_release_id,
    web_plist_label,
    write_release_entry,
)
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink

from .bridges import discover_bridges, stage_bridge_venv
from .config import RootConfig

_SHA_ADAPTER: TypeAdapter[str] = TypeAdapter(GitSha)

HarnessStageFn = Callable[[Path, str, RootConfig, SubprocessRunner, int], Path | None]
WebPoolStageFn = Callable[[Path, RootConfig, SubprocessRunner], None]
HostStageFn = Callable[[Path, str, str, RootConfig, SubprocessRunner], Path]
BridgeStageFn = Callable[[Path, str, str, RootConfig, SubprocessRunner], tuple[str, ...]]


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


def _validate_indexer_candidate(
    config: RootConfig,
    candidate: Path,
    *,
    run: SubprocessRunner,
    uid: int,
) -> None:
    if config.deploy.sidecars.memory_indexer is None:
        return
    credentials = read_host_credentials(
        config.host_home,
        None
        if config.credentials_file is None
        else config.credentials_file.relative_to(config.host_home),
        uid=uid,
    )
    context = make_unit_context(
        host_home=config.host_home,
        user_home=config.user_home,
        config_path=config.config_path,
        node=config.node,
        deploy=config.deploy,
        agents_dir=config.agents_dir,
        credentials_file=config.credentials_file,
        credentials=credentials,
        memory_search_uri=config.memory_search_uri,
    )
    executable, command, *args = memory_indexer_command(context, candidate)
    code, output = run(
        [executable, command, "--check-config", *args],
        memory_indexer_environment(context),
        cwd=config.host_home,
        operation=DeployOperation.PREFLIGHT,
    )
    if code:
        raise ValueError(f"Memory indexer configuration rejected: {output.strip()}")
    selected = harness_root(config.meiva_home) / "current" / "bin" / "meiva-harness"
    unit = render_memory_indexer(context, selected, uid=uid)
    with TemporaryDirectory(dir=candidate.parent) as scratch:
        path = Path(scratch) / unit.path.name
        _ = path.write_bytes(unit.content)
        code, output = run(
            ["plutil", "-lint", str(path)], None, operation=DeployOperation.PREFLIGHT
        )
    if code:
        raise ValueError(f"Memory indexer plist rejected: {output.strip()}")


def _check_harness_version(
    candidate: Path,
    sha: str,
    config: RootConfig,
    *,
    run: SubprocessRunner,
) -> None:
    context = make_unit_context(
        host_home=config.host_home,
        user_home=config.user_home,
        config_path=config.config_path,
        node=config.node,
        deploy=config.deploy,
        agents_dir=config.agents_dir,
        credentials_file=config.credentials_file,
        memory_search_uri=config.memory_search_uri,
    )
    code, output = run(
        [str(candidate), "--version"],
        memory_indexer_environment(context),
        cwd=candidate.parents[1],
        operation=DeployOperation.PREFLIGHT,
    )
    if code or output.strip() != f"Meiva Harness ARP 2 ({sha})":
        raise ValueError(f"MH version preflight failed: {output.strip()}")


def _default_stage_harness(
    source_root: Path,
    sha: str,
    config: RootConfig,
    run: SubprocessRunner,
    uid: int,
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
        _check_harness_version(candidate, sha, config, run=run)
        _validate_indexer_candidate(config, candidate, run=run, uid=uid)
    except Exception:
        if created:
            shutil.rmtree(release, ignore_errors=True)
        raise
    return release


def _web_enabled(config: RootConfig) -> bool:
    return (
        config.deploy.web_label is not None
        or (config.agents_dir / f"{web_plist_label(config.node)}.plist").is_file()
    )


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
        single_origin=deploy.single_origin,
        run=build_runner,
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
            unit="meiva-meta-harness",
            config=config.deploy,
            homes=homes,
            run=run,
            expected_sha=sha,
        )
        _ = write_release_entry(release_dir)
        if _web_enabled(config):
            install_web_output(source_root, release_dir)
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
        run_host_preflight(
            venv_python=venv_python,
            release_dir=release_dir,
            home=config.host_home,
            user_home=config.user_home,
            meiva_home=preflight_home,
            out=host_plist_path(layout, release_id),
            path_env=config.deploy.extra_path,
            run_subprocess=run,
            network=config.deploy.env,
        )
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
    bridges = discover_bridges(config.agents_dir)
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


def default_stage_steps() -> StageSteps:
    """Production staging step wiring reusing `host_deploy` builders."""
    return StageSteps(
        stage_harness=_default_stage_harness,
        stage_web_pools=_default_stage_web_pools,
        stage_host=_default_stage_host,
        stage_bridges=_default_stage_bridges,
    )


def _check_not_selected(layout: HostLayout, release_id: str) -> None:
    target = (layout.releases_dir / release_id).resolve()
    for link in (layout.current_link, layout.previous_link):
        selected = read_symlink_target(link)
        if selected is not None and selected.resolve() == target:
            raise ValueError(f"Cannot restage selected release: {release_id}")


def stage_release(
    *,
    archive_path: Path,
    release_id: str,
    sha: str,
    include_bridges: bool,
    config: RootConfig,
    run_subprocess: SubprocessRunner,
    uid: int,
    steps: StageSteps | None = None,
    disk_free_bytes: DiskFreeLookup = default_disk_free_bytes,
) -> StageOutcome:
    """Extract and stage a release archive; always remove the extracted tree on exit."""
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
    try:
        source_root = extract_release_archive(archive_path, extract_dir)
        _validate_archive_sha(source_root, validated_sha)
        _ = active_steps.stage_harness(source_root, validated_sha, config, run_subprocess, uid)
        active_steps.stage_web_pools(source_root, config, run_subprocess)
        _ = active_steps.stage_host(
            source_root, validated_id, validated_sha, config, run_subprocess
        )
        staged_bridges: tuple[str, ...] = ()
        if include_bridges:
            staged_bridges = active_steps.stage_bridges(
                source_root, validated_id, validated_sha, config, run_subprocess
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
    "StageOutcome",
    "StageSteps",
    "WebPoolStageFn",
    "default_stage_steps",
    "extract_release_archive",
    "stage_release",
]
