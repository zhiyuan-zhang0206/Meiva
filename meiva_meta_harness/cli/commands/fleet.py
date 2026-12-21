"""Zero-SSH `meiva fleet status|stop|start|update` commands over `meiva-root` HTTP."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from base.api_contracts.host.root import RootLifecycleRequest
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.host_root.archive import (
    ArchiveGitRunner,
    build_release_archive,
    default_archive_git,
)
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.orchestrate import (
    FleetOperationResult,
    fleet_start,
    fleet_status,
    fleet_stop,
    fleet_update,
)
from meiva_meta_harness.host_root.targets import (
    RootTarget,
    parse_host_selector,
    resolve_fleet_root_targets,
)


def client_context(
    root_client: RootControlClient | None,
) -> AbstractContextManager[RootControlClient]:
    """Use an injected client without closing it, or open and close a fresh one."""
    return RootControlClient() if root_client is None else nullcontext(root_client)


def build_lifecycle_request(
    *,
    timeout_s: float | None,
    force: bool = False,
    skip_bridges: bool = False,
    is_stop: bool = False,
) -> RootLifecycleRequest:
    """Build a `RootLifecycleRequest` from CLI flags."""
    if is_stop:
        drain = 0.0 if force else (120.0 if timeout_s is None else timeout_s)
        return RootLifecycleRequest(
            include_bridges=not skip_bridges,
            drain_timeout_s=drain,
        )
    health = 180.0 if timeout_s is None else timeout_s
    web_health = 30.0 if timeout_s is None else timeout_s
    return RootLifecycleRequest(
        include_bridges=not skip_bridges,
        health_timeout_s=health,
        web_health_timeout_s=web_health,
    )


def format_operation_result(result: FleetOperationResult, *, as_json: bool) -> str:
    """Render a `FleetOperationResult` as JSON or a compact aligned table."""
    if as_json:
        return json.dumps(result.to_dict(), indent=2)
    node_width = max([len("NODE"), *(len(h.node) for h in result.hosts)])
    endpoint_width = max([len("ENDPOINT"), *(len(h.endpoint) for h in result.hosts)])
    status_width = max([len("STATUS"), *(len(h.status) for h in result.hosts)])
    lines = [
        f"{'NODE':<{node_width}}  {'ENDPOINT':<{endpoint_width}}  {'STATUS':<{status_width}}  DETAIL"
    ]
    for host in result.hosts:
        lines.append(
            f"{host.node:<{node_width}}  {host.endpoint:<{endpoint_width}}  "
            f"{host.status:<{status_width}}  {host.detail}"
        )
    if result.summary:
        lines.append(result.summary)
    return "\n".join(lines)


def emit_error(
    runtime: CommandRuntime,
    *,
    label: str,
    exc: BaseException,
    as_json: bool,
) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=runtime.terminal.stdout)
    else:
        print(f"{label}: {exc}", file=runtime.terminal.stderr)
    return 1


def _resolve_targets(
    runtime: CommandRuntime, hosts: Sequence[str] | None
) -> tuple[RootTarget, ...]:
    parsed_hosts = parse_host_selector(hosts)
    return resolve_fleet_root_targets(
        runtime.host_home,
        user_home=runtime.session.user_home,
        hosts=parsed_hosts,
    )


def run_update_for_targets(
    runtime: CommandRuntime,
    targets: Sequence[RootTarget],
    *,
    label: str,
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
    repo_path = runtime.checkout if repo is None else repo
    try:
        with runtime.scratch.make(prefix="meiva-release-") as scratch_dir:
            archive = build_release_archive(
                repo_path,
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
                    stop_first=stop_first,
                    force=force,
                    include_bridges=not skip_bridges,
                    prune=not no_prune,
                    health_timeout_s=180.0 if timeout_s is None else timeout_s,
                    web_health_timeout_s=30.0 if timeout_s is None else timeout_s,
                )
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label=label, exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_fleet_status(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        targets = _resolve_targets(runtime, hosts)
        with client_context(root_client) as client:
            result = fleet_status(targets, client)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva fleet status", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_fleet_stop(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    force: bool = False,
    timeout_s: float | None = None,
    skip_bridges: bool = False,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        targets = _resolve_targets(runtime, hosts)
        req = build_lifecycle_request(
            timeout_s=timeout_s, force=force, skip_bridges=skip_bridges, is_stop=True
        )
        with client_context(root_client) as client:
            result = fleet_stop(targets, client, req)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva fleet stop", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_fleet_start(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    timeout_s: float | None = None,
    skip_bridges: bool = False,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        targets = _resolve_targets(runtime, hosts)
        req = build_lifecycle_request(timeout_s=timeout_s, skip_bridges=skip_bridges)
        with client_context(root_client) as client:
            result = fleet_start(targets, client, req)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva fleet start", exc=exc, as_json=as_json)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


def cmd_fleet_update(
    runtime: CommandRuntime,
    *,
    repo: Path | None = None,
    ref: str = "HEAD",
    hosts: Sequence[str] | None = None,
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
        targets = _resolve_targets(runtime, hosts)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva fleet update", exc=exc, as_json=as_json)
    return run_update_for_targets(
        runtime,
        targets,
        label="meiva fleet update",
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


__all__ = [
    "build_lifecycle_request",
    "client_context",
    "cmd_fleet_start",
    "cmd_fleet_status",
    "cmd_fleet_stop",
    "cmd_fleet_update",
    "emit_error",
    "format_operation_result",
    "run_update_for_targets",
]
