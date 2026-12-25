"""`meiva start|stop|update` for this host or the fleet, talking strictly to `meiva-root`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from base.api_contracts.host.root import RootLifecycleRequest
from meiva_meta_harness.cli.commands.fleet import (
    client_context,
    emit_error,
    format_operation_result,
)
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.host_root.archive import (
    ArchiveGitRunner,
    build_release_archive,
    default_archive_git,
    resolve_release_ref,
)
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.orchestrate import (
    fleet_activate,
    fleet_start,
    fleet_stop,
    fleet_update,
)
from meiva_meta_harness.host_root.targets import (
    RootTarget,
    parse_host_selector,
    resolve_fleet_root_targets,
    resolve_local_root_target,
)


def _resolve_targets(
    runtime: CommandRuntime, hosts: Sequence[str] | None, *, all_hosts: bool
) -> tuple[RootTarget, ...]:
    """This host, the `--hosts` selection, or every configured host for `--all`."""
    user_home = runtime.session.user_home
    if hosts is None and not all_hosts:
        return (resolve_local_root_target(runtime.host_home, user_home=user_home),)
    return resolve_fleet_root_targets(
        runtime.host_home, user_home=user_home, hosts=parse_host_selector(hosts)
    )


def cmd_host_start(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    all_hosts: bool = False,
    timeout_s: float | None = None,
    skip_bridges: bool = False,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        targets = _resolve_targets(runtime, hosts, all_hosts=all_hosts)
        req = RootLifecycleRequest(
            include_bridges=not skip_bridges,
            health_timeout_s=180.0 if timeout_s is None else timeout_s,
            web_health_timeout_s=30.0 if timeout_s is None else timeout_s,
        )
        with client_context(root_client) as client:
            result = fleet_start(targets, client, req)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva start", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_host_stop(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    all_hosts: bool = False,
    timeout_s: float | None = None,
    force: bool = False,
    skip_bridges: bool = False,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        targets = _resolve_targets(runtime, hosts, all_hosts=all_hosts)
        drain_s = 120.0 if timeout_s is None else timeout_s
        req = RootLifecycleRequest(
            include_bridges=not skip_bridges,
            drain_timeout_s=0.0 if force else drain_s,
        )
        with client_context(root_client) as client:
            result = fleet_stop(targets, client, req)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva stop", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_host_update(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    all_hosts: bool = False,
    repo: Path | None = None,
    ref: str,
    stage_only: bool = False,
    activate_only: bool = False,
    force: bool = False,
    skip_bridges: bool = False,
    timeout_s: float | None = None,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
    run_git: ArchiveGitRunner = default_archive_git,
) -> int:
    if stage_only and activate_only:
        return emit_error(
            runtime,
            label="meiva update",
            exc=ValueError("--stage-only and --activate-only are mutually exclusive"),
            as_json=as_json,
        )
    if not activate_only and repo is None:
        return emit_error(
            runtime,
            label="meiva update",
            exc=ValueError("--repo is required unless --activate-only is set"),
            as_json=as_json,
        )
    try:
        health_timeout_s = 180.0 if timeout_s is None else timeout_s
        web_health_timeout_s = 30.0 if timeout_s is None else timeout_s
        if activate_only:
            release_id, sha = resolve_release_ref(ref, repo_path=repo, run_git=run_git)
            targets = _resolve_targets(runtime, hosts, all_hosts=all_hosts)
            with client_context(root_client) as client:
                result = fleet_activate(
                    targets,
                    client,
                    release_id=release_id,
                    sha=sha,
                    force=force,
                    include_bridges=not skip_bridges,
                    health_timeout_s=health_timeout_s,
                    web_health_timeout_s=web_health_timeout_s,
                    monotonic=runtime.timers.monotonic,
                )
        elif repo is None:
            return emit_error(
                runtime,
                label="meiva update",
                exc=ValueError("--repo is required unless --activate-only is set"),
                as_json=as_json,
            )
        else:
            targets = _resolve_targets(runtime, hosts, all_hosts=all_hosts)
            with runtime.scratch.make(prefix="meiva-release-") as scratch_dir:
                archive = build_release_archive(
                    repo,
                    ref,
                    scratch_dir / "release.tar.gz",
                    run_git=run_git,
                )
                with client_context(root_client) as client:
                    result = fleet_update(
                        targets,
                        client,
                        archive=archive,
                        stage_only=stage_only,
                        force=force,
                        include_bridges=not skip_bridges,
                        health_timeout_s=health_timeout_s,
                        web_health_timeout_s=web_health_timeout_s,
                        monotonic=runtime.timers.monotonic,
                    )
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva update", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


__all__ = ["cmd_host_start", "cmd_host_stop", "cmd_host_update"]
