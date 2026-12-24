"""`meiva fleet status` over `meiva-root` HTTP, and the output shared with the lifecycle verbs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace

from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.orchestrate import FleetOperationResult, fleet_status
from meiva_meta_harness.host_root.targets import parse_host_selector, resolve_fleet_root_targets


def client_context(
    root_client: RootControlClient | None,
) -> AbstractContextManager[RootControlClient]:
    """Use an injected client without closing it, or open and close a fresh one."""
    return RootControlClient() if root_client is None else nullcontext(root_client)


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
        lines.extend(f"  does not work: {line}" for line in host.degraded)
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


def name_differing_releases(result: FleetOperationResult) -> FleetOperationResult:
    """Say in the summary when the Hosts that answered run different releases."""
    releases: dict[str, list[str]] = {}
    for host in result.hosts:
        release = None if host.data is None else host.data.get("current_release")
        if isinstance(release, str):
            releases.setdefault(release, []).append(host.node)
    if len(releases) < 2:
        return result
    listed = "; ".join(f"{release} on {', '.join(nodes)}" for release, nodes in releases.items())
    return replace(result, summary=f"{result.summary}; releases differ: {listed}")


def cmd_fleet_status(
    runtime: CommandRuntime,
    *,
    hosts: Sequence[str] | None = None,
    as_json: bool = False,
    root_client: RootControlClient | None = None,
) -> int:
    try:
        targets = resolve_fleet_root_targets(
            runtime.host_home,
            user_home=runtime.session.user_home,
            hosts=parse_host_selector(hosts),
        )
        with client_context(root_client) as client:
            result = fleet_status(targets, client)
    except (OSError, RuntimeError, ValueError) as exc:
        return emit_error(runtime, label="meiva fleet status", exc=exc, as_json=as_json)
    result = name_differing_releases(result)
    print(format_operation_result(result, as_json=as_json), file=runtime.terminal.stdout)
    return 0 if result.ok else 1


__all__ = [
    "client_context",
    "cmd_fleet_status",
    "emit_error",
    "format_operation_result",
]
