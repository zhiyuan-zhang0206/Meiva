"""One-shot release staging and pruning invoked by the Rust supervisor."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from base.paths import harness_root
from meiva_meta_harness.host_deploy import (
    RUST_BUILD_MARKER,
    HostLayout,
    HostUnits,
    SubprocessRunner,
    effective_web_label,
    ensure_rust_builds,
    ensure_shared_node_modules,
    ensure_web_build,
    install_rust_output,
    install_unit_venv,
    install_web_output,
    prune_harness_releases,
    prune_stale_staging,
    prune_superseded,
    read_symlink_target,
    release_distribution,
    render_host_units,
    run_backend_preflight,
    run_harness_preflight,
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

_log = logging.getLogger(__name__)

HarnessStageFn = Callable[[Path, str, RootConfig, SubprocessRunner], Path | None]
WebPoolStageFn = Callable[[Path, RootConfig, SubprocessRunner], None]
RustPoolStageFn = Callable[[Path, RootConfig, SubprocessRunner], bool]
HostStageFn = Callable[[Path, str, str, RootConfig, SubprocessRunner], Path]
BridgeStageFn = Callable[[Path, str, str, RootConfig, SubprocessRunner], tuple[str, ...]]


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
class StageSteps:
    """Injectable step implementations used by `stage_release`."""

    stage_harness: HarnessStageFn
    stage_web_pools: WebPoolStageFn
    stage_host: HostStageFn
    stage_bridges: BridgeStageFn
    stage_rust_pools: RustPoolStageFn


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


__all__ = [
    "BridgeStageFn",
    "HarnessStageFn",
    "HostStageFn",
    "RustPoolStageFn",
    "StagePruneSummary",
    "StageSteps",
    "WebPoolStageFn",
    "default_stage_steps",
    "render_release_units",
    "run_default_prune_steps",
]
