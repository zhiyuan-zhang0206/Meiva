"""Zero-SSH orchestration for single-host and fleet `meiva-root` operations."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from base.api_contracts.host.transport.supervisor.root import (
    RootActivateRequest,
    RootLifecycleRequest,
    RootStatusReply,
)
from mmhr.host_deploy import Monotonic, elapsed_seconds

from .archive import ReleaseArchive
from .client import RootControlClient
from .targets import RootTarget


@dataclass(frozen=True, slots=True)
class HostOperationResult:
    """Per-host outcome reported by single-host and fleet commands."""

    node: str
    endpoint: str
    is_local: bool
    ok: bool
    status: str
    detail: str
    data: dict[str, object] | None = None
    # What does not work on a host whose core serves; the operation succeeded all the same.
    degraded: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "node": self.node,
            "endpoint": self.endpoint,
            "is_local": self.is_local,
            "ok": self.ok,
            "status": self.status,
            "detail": self.detail,
        }
        if self.degraded:
            payload["degraded"] = list(self.degraded)
        if self.data is not None:
            payload["data"] = self.data
        return payload


@dataclass(frozen=True, slots=True)
class FleetOperationResult:
    """Aggregate result for a `status`, `stop`, `start`, or `update` run."""

    action: str
    ok: bool
    hosts: tuple[HostOperationResult, ...]
    release_id: str | None = None
    sha: str | None = None
    aborted_before_activate: bool = False
    summary: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "action": self.action,
            "ok": self.ok,
            "aborted_before_activate": self.aborted_before_activate,
            "summary": self.summary,
            "hosts": [host.to_dict() for host in self.hosts],
        }
        if self.release_id is not None:
            payload["release_id"] = self.release_id
        if self.sha is not None:
            payload["sha"] = self.sha
        return payload


def _run_parallel(
    targets: Sequence[RootTarget],
    fn: Callable[[RootTarget], HostOperationResult],
) -> list[HostOperationResult]:
    if not targets:
        return []
    if len(targets) == 1:
        return [fn(targets[0])]
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = [pool.submit(fn, target) for target in targets]
        return [future.result() for future in futures]


def _order_like(
    targets: Sequence[RootTarget], results: Sequence[HostOperationResult]
) -> tuple[HostOperationResult, ...]:
    by_node = {item.node: item for item in results}
    return tuple(by_node[target.node] for target in targets if target.node in by_node)


def _split_remote_local(
    targets: Sequence[RootTarget],
) -> tuple[list[RootTarget], list[RootTarget]]:
    remotes = [target for target in targets if not target.is_local]
    locals_ = [target for target in targets if target.is_local]
    return remotes, locals_


def _degraded(reply: RootStatusReply) -> tuple[str, ...]:
    has_web = any(svc.name == "web" for svc in reply.services)
    web = ("web: it does not serve /login",) if has_web and not reply.web_healthy else ()
    return (*web, *reply.degraded)


def _with_degraded(summary: str, hosts: Sequence[HostOperationResult]) -> str:
    """The summary of a run, naming every host on which something does not work."""
    named = [f"{host.node} ({len(host.degraded)})" for host in hosts if host.degraded]
    return f"{summary}; degraded: {', '.join(named)}" if named else summary


def _status_one(target: RootTarget, client: RootControlClient) -> HostOperationResult:
    try:
        reply = client.status(target)
    except Exception as exc:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="unreachable",
            detail=str(exc),
        )
    # A host that was stopped has nothing to report.
    degraded = _degraded(reply) if any(one.running for one in reply.services) else ()
    root = "unknown" if reply.root_sha is None else reply.root_sha[:10]
    detail = (
        f"release={reply.current_release or '-'} root={root} "
        f"host_healthy={reply.host_healthy} web_healthy={reply.web_healthy} "
        f"bridges={len(reply.bridges)}"
    )
    return HostOperationResult(
        node=target.node,
        endpoint=target.base_url,
        is_local=target.is_local,
        ok=reply.host_healthy,
        status=("unhealthy" if not reply.host_healthy else "degraded" if degraded else "healthy"),
        detail=detail,
        data=reply.model_dump(mode="json"),
        degraded=degraded,
    )


def _lifecycle_one(
    target: RootTarget,
    client: RootControlClient,
    req: RootLifecycleRequest,
    *,
    action: str,
) -> HostOperationResult:
    try:
        reply = client.start(target, req) if action == "start" else client.stop(target, req)
    except Exception as exc:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="failed",
            detail=str(exc),
        )
    if not reply.ok:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="failed",
            detail=reply.error or f"{action} reported ok=false",
            data=reply.model_dump(mode="json"),
        )
    count = len(reply.stopped_or_started)
    verb = "started" if action == "start" else "stopped"
    return HostOperationResult(
        node=target.node,
        endpoint=target.base_url,
        is_local=target.is_local,
        ok=True,
        status="degraded" if reply.degraded else verb,
        detail=f"{verb} {count} unit(s)",
        data=reply.model_dump(mode="json"),
        degraded=reply.degraded,
    )


def _elapsed_suffix(start: float | None, monotonic: Monotonic | None) -> str:
    if start is None or monotonic is None:
        return ""
    return f" in {elapsed_seconds(start, monotonic()):.1f}s"


def _stage_one(
    target: RootTarget,
    client: RootControlClient,
    *,
    archive: ReleaseArchive,
    include_bridges: bool,
    monotonic: Monotonic | None = None,
) -> HostOperationResult:
    t0 = monotonic() if monotonic is not None else None
    try:
        reply = client.stage(
            target,
            archive.path,
            release_sha=archive.sha,
            release_id=archive.release_id,
            include_bridges=include_bridges,
        )
    except Exception as exc:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="stage_failed",
            detail=str(exc),
        )
    if not reply.ok:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="stage_failed",
            detail=reply.error or "stage reported ok=false",
            data=reply.model_dump(mode="json"),
        )
    suffix = _elapsed_suffix(t0, monotonic)
    return HostOperationResult(
        node=target.node,
        endpoint=target.base_url,
        is_local=target.is_local,
        ok=True,
        status="staged",
        detail=f"staged {reply.release_id} (bridges={len(reply.staged_bridges)}){suffix}",
        data=reply.model_dump(mode="json"),
    )


def _activate_one(
    target: RootTarget,
    client: RootControlClient,
    req: RootActivateRequest,
    *,
    monotonic: Monotonic | None = None,
) -> HostOperationResult:
    t0 = monotonic() if monotonic is not None else None
    try:
        reply = client.activate(target, req)
    except Exception as exc:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="activate_failed",
            detail=str(exc),
        )
    if not reply.ok:
        return HostOperationResult(
            node=target.node,
            endpoint=target.base_url,
            is_local=target.is_local,
            ok=False,
            status="activate_failed",
            detail=reply.error or "activate reported ok=false",
            data=reply.model_dump(mode="json"),
        )
    suffix = _elapsed_suffix(t0, monotonic)
    return HostOperationResult(
        node=target.node,
        endpoint=target.base_url,
        is_local=target.is_local,
        ok=True,
        status="degraded" if reply.degraded else "active",
        detail=(
            f"current={reply.current_release or '-'} "
            f"services={len(reply.restarted_services)} bridges={len(reply.restarted_bridges)}"
            f"{suffix}"
        ),
        data=reply.model_dump(mode="json"),
        degraded=reply.degraded,
    )


def _run_remote_then_local(
    targets: Sequence[RootTarget],
    step: Callable[[RootTarget], HostOperationResult],
    *,
    skip_reason: str,
) -> list[HostOperationResult]:
    remotes, locals_ = _split_remote_local(targets)
    results = _run_parallel(remotes, step)
    if locals_:
        if any(not item.ok for item in results):
            for local in locals_:
                results.append(
                    HostOperationResult(
                        node=local.node,
                        endpoint=local.base_url,
                        is_local=True,
                        ok=False,
                        status="skipped",
                        detail=skip_reason,
                    )
                )
        else:
            results.extend(_run_parallel(locals_, step))
    return results


def fleet_status(
    targets: Sequence[RootTarget],
    client: RootControlClient,
) -> FleetOperationResult:
    """Query `GET /root/v1/status` concurrently across all targets."""
    raw = _run_parallel(targets, lambda target: _status_one(target, client))
    ordered = _order_like(targets, raw)
    ok = all(item.ok for item in ordered)
    healthy_count = sum(1 for item in ordered if item.status == "healthy")
    return FleetOperationResult(
        action="status",
        ok=ok,
        hosts=ordered,
        summary=_with_degraded(f"{healthy_count}/{len(ordered)} host(s) healthy", ordered),
    )


def fleet_stop(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    req: RootLifecycleRequest,
) -> FleetOperationResult:
    """Stop remote hosts first in parallel, then the local host last."""
    raw = _run_remote_then_local(
        targets,
        lambda target: _lifecycle_one(target, client, req, action="stop"),
        skip_reason="skipped local stop because a remote host failed",
    )
    ordered = _order_like(targets, raw)
    ok = all(item.ok for item in ordered)
    stopped_count = sum(1 for item in ordered if item.ok)
    return FleetOperationResult(
        action="stop",
        ok=ok,
        hosts=ordered,
        summary=_with_degraded(f"{stopped_count}/{len(ordered)} host(s) stopped", ordered),
    )


def fleet_start(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    req: RootLifecycleRequest,
) -> FleetOperationResult:
    """Start all target hosts concurrently."""
    raw = _run_parallel(targets, lambda target: _lifecycle_one(target, client, req, action="start"))
    ordered = _order_like(targets, raw)
    ok = all(item.ok for item in ordered)
    started_count = sum(1 for item in ordered if item.ok)
    return FleetOperationResult(
        action="start",
        ok=ok,
        hosts=ordered,
        summary=_with_degraded(f"{started_count}/{len(ordered)} host(s) started", ordered),
    )


def _stage_abort_result(
    targets: Sequence[RootTarget],
    stage_results: Sequence[HostOperationResult],
    archive: ReleaseArchive,
) -> FleetOperationResult:
    ordered = _order_like(targets, stage_results)
    failed_nodes = [item.node for item in ordered if not item.ok]
    return FleetOperationResult(
        action="update",
        ok=False,
        hosts=ordered,
        release_id=archive.release_id,
        sha=archive.sha,
        aborted_before_activate=True,
        summary=(
            f"aborted before activate: staging {archive.release_id} failed on "
            f"{', '.join(failed_nodes)}"
        ),
    )


def _activate_phase(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    *,
    release_id: str,
    sha: str | None,
    req: RootActivateRequest,
    monotonic: Monotonic | None = None,
) -> FleetOperationResult:
    activate_results = _run_remote_then_local(
        targets,
        lambda target: _activate_one(target, client, req, monotonic=monotonic),
        skip_reason="skipped local activation because a remote host failed",
    )
    ordered = _order_like(targets, activate_results)
    ok = all(item.ok for item in ordered)
    active_count = sum(1 for item in ordered if item.ok)
    summary = (
        f"updated {active_count}/{len(ordered)} host(s) to {release_id}"
        if ok
        else f"update incomplete: {active_count}/{len(ordered)} host(s) active on {release_id}"
    )
    return FleetOperationResult(
        action="update",
        ok=ok,
        hosts=ordered,
        release_id=release_id,
        sha=sha,
        summary=_with_degraded(summary, ordered),
    )


def fleet_activate(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    *,
    release_id: str,
    sha: str | None = None,
    force: bool = False,
    include_bridges: bool = True,
    drain_timeout_s: float = 120.0,
    health_timeout_s: float = 180.0,
    web_health_timeout_s: float = 30.0,
    monotonic: Monotonic | None = None,
) -> FleetOperationResult:
    """Activate an already-staged release across remotes before local without staging."""
    activate_req = RootActivateRequest(
        release_id=release_id,
        include_bridges=include_bridges,
        force=force,
        drain_timeout_s=0.0 if force else drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
    )
    return _activate_phase(
        targets,
        client,
        release_id=release_id,
        sha=sha,
        req=activate_req,
        monotonic=monotonic,
    )


def fleet_update(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    *,
    archive: ReleaseArchive,
    stage_only: bool = False,
    force: bool = False,
    include_bridges: bool = True,
    drain_timeout_s: float = 120.0,
    health_timeout_s: float = 180.0,
    web_health_timeout_s: float = 30.0,
    monotonic: Monotonic | None = None,
) -> FleetOperationResult:
    """Stage across all targets fail-closed, then activate remotes before local."""
    stage_results = _run_parallel(
        targets,
        lambda target: _stage_one(
            target,
            client,
            archive=archive,
            include_bridges=include_bridges,
            monotonic=monotonic,
        ),
    )
    if any(not item.ok for item in stage_results):
        return _stage_abort_result(targets, stage_results, archive)

    if stage_only:
        ordered = _order_like(targets, stage_results)
        return FleetOperationResult(
            action="update",
            ok=True,
            hosts=ordered,
            release_id=archive.release_id,
            sha=archive.sha,
            summary=f"staged {archive.release_id} on {len(ordered)} host(s)",
        )

    return fleet_activate(
        targets,
        client,
        release_id=archive.release_id,
        sha=archive.sha,
        force=force,
        include_bridges=include_bridges,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
        monotonic=monotonic,
    )


__all__ = [
    "FleetOperationResult",
    "HostOperationResult",
    "fleet_activate",
    "fleet_start",
    "fleet_status",
    "fleet_stop",
    "fleet_update",
]
