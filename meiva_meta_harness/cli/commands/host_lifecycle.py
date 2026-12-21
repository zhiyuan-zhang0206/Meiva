"""Local `meiva start|stop|update` commands talking strictly to `meiva-root` over HTTP."""

from __future__ import annotations

from pathlib import Path

from meiva_meta_harness.cli.commands.fleet import (
    build_lifecycle_request,
    client_context,
    emit_error,
    format_operation_result,
    run_update_for_targets,
)
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.host_root.archive import ArchiveGitRunner, default_archive_git
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.orchestrate import fleet_start, fleet_stop
from meiva_meta_harness.host_root.targets import resolve_local_root_target


def cmd_host_start(
    runtime: CommandRuntime,
    *,
    timeout_s: float | None = None,
    skip_bridges: bool = False,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        target = resolve_local_root_target(runtime.host_home, user_home=runtime.session.user_home)
        req = build_lifecycle_request(timeout_s=timeout_s, skip_bridges=skip_bridges)
        with client_context(root_client) as client:
            result = fleet_start((target,), client, req)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva start", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_host_stop(
    runtime: CommandRuntime,
    *,
    timeout_s: float | None = None,
    force: bool = False,
    skip_bridges: bool = False,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        target = resolve_local_root_target(runtime.host_home, user_home=runtime.session.user_home)
        req = build_lifecycle_request(
            timeout_s=timeout_s, force=force, skip_bridges=skip_bridges, is_stop=True
        )
        with client_context(root_client) as client:
            result = fleet_stop((target,), client, req)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva stop", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_host_update(
    runtime: CommandRuntime,
    *,
    repo: Path | None = None,
    ref: str = "HEAD",
    stage_only: bool = False,
    stop_first: bool = False,
    force: bool = False,
    skip_bridges: bool = False,
    no_prune: bool = False,
    timeout_s: float | None = None,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
    run_git: ArchiveGitRunner = default_archive_git,
) -> int:
    try:
        target = resolve_local_root_target(runtime.host_home, user_home=runtime.session.user_home)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva update", exc=exc, as_json=as_json)
    return run_update_for_targets(
        runtime,
        (target,),
        label="meiva update",
        repo=repo,
        ref=ref,
        stage_only=stage_only,
        stop_first=stop_first,
        force=force,
        skip_bridges=skip_bridges,
        no_prune=no_prune,
        timeout_s=timeout_s,
        as_json=as_json,
        root_client=root_client,
        run_git=run_git,
    )


__all__ = ["cmd_host_start", "cmd_host_stop", "cmd_host_update"]
