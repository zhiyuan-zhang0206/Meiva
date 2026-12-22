"""Zero-SSH orchestration for single-host and fleet `meiva-root` operations."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from base.api_contracts.host.root import (
    RootActivateRequest,
    RootLifecycleRequest,
    RootStatusReply,
)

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

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "node": self.node,
            "endpoint": self.endpoint,
            "is_local": self.is_local,
            "ok": self.ok,
            "status": self.status,
            "detail": self.detail,
        }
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


def _is_healthy_status(reply: RootStatusReply) -> bool:
    has_web = any(svc.name == "web" for svc in reply.services)
    return reply.host_healthy and (not has_web or reply.web_healthy)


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
    healthy = _is_healthy_status(reply)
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
        ok=healthy,
        status="healthy" if healthy else "unhealthy",
        detail=detail,
        data=reply.model_dump(mode="json"),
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
        status=verb,
        detail=f"{verb} {count} unit(s)",
        data=reply.model_dump(mode="json"),
    )


def _stage_one(
    target: RootTarget,
    client: RootControlClient,
    *,
    archive: ReleaseArchive,
    include_bridges: bool,
) -> HostOperationResult:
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
    return HostOperationResult(
        node=target.node,
        endpoint=target.base_url,
        is_local=target.is_local,
        ok=True,
        status="staged",
        detail=f"staged {reply.release_id} (bridges={len(reply.staged_bridges)})",
        data=reply.model_dump(mode="json"),
    )


def _activate_one(
    target: RootTarget,
    client: RootControlClient,
    req: RootActivateRequest,
) -> HostOperationResult:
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
    return HostOperationResult(
        node=target.node,
        endpoint=target.base_url,
        is_local=target.is_local,
        ok=True,
        status="active",
        detail=(
            f"current={reply.current_release or '-'} "
            f"services={len(reply.restarted_services)} bridges={len(reply.restarted_bridges)}"
        ),
        data=reply.model_dump(mode="json"),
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
    healthy_count = sum(1 for item in ordered if item.ok)
    return FleetOperationResult(
        action="status",
        ok=ok,
        hosts=ordered,
        summary=f"{healthy_count}/{len(ordered)} host(s) healthy",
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
        summary=f"{stopped_count}/{len(ordered)} host(s) stopped",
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
        summary=f"{started_count}/{len(ordered)} host(s) started",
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


def _stop_first_phase(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    *,
    archive: ReleaseArchive,
    include_bridges: bool,
    force: bool,
    drain_timeout_s: float,
    health_timeout_s: float,
    web_health_timeout_s: float,
) -> FleetOperationResult | None:
    stop_req = RootLifecycleRequest(
        include_bridges=include_bridges,
        drain_timeout_s=0.0 if force else drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
    )
    stop_results = _run_remote_then_local(
        targets,
        lambda target: _lifecycle_one(target, client, stop_req, action="stop"),
        skip_reason="skipped local stop because a remote host failed",
    )
    if all(item.ok for item in stop_results):
        return None
    ordered = _order_like(targets, stop_results)
    failed_nodes = [item.node for item in ordered if not item.ok]
    return FleetOperationResult(
        action="update",
        ok=False,
        hosts=ordered,
        release_id=archive.release_id,
        sha=archive.sha,
        aborted_before_activate=True,
        summary=f"aborted before activate: --stop-first failed on {', '.join(failed_nodes)}",
    )


def _activate_phase(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    *,
    archive: ReleaseArchive,
    req: RootActivateRequest,
) -> FleetOperationResult:
    activate_results = _run_remote_then_local(
        targets,
        lambda target: _activate_one(target, client, req),
        skip_reason="skipped local activation because a remote host failed",
    )
    ordered = _order_like(targets, activate_results)
    ok = all(item.ok for item in ordered)
    active_count = sum(1 for item in ordered if item.ok)
    summary = (
        f"updated {active_count}/{len(ordered)} host(s) to {archive.release_id}"
        if ok
        else f"update incomplete: {active_count}/{len(ordered)} host(s) active on {archive.release_id}"
    )
    return FleetOperationResult(
        action="update",
        ok=ok,
        hosts=ordered,
        release_id=archive.release_id,
        sha=archive.sha,
        summary=summary,
    )


def fleet_update(
    targets: Sequence[RootTarget],
    client: RootControlClient,
    *,
    archive: ReleaseArchive,
    stage_only: bool = False,
    stop_first: bool = False,
    force: bool = False,
    include_bridges: bool = True,
    prune: bool = True,
    drain_timeout_s: float = 120.0,
    health_timeout_s: float = 180.0,
    web_health_timeout_s: float = 30.0,
) -> FleetOperationResult:
    """Stage across all targets fail-closed, optionally stop, then activate remotes before local."""
    stage_results = _run_parallel(
        targets,
        lambda target: _stage_one(
            target,
            client,
            archive=archive,
            include_bridges=include_bridges,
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

    if stop_first:
        aborted = _stop_first_phase(
            targets,
            client,
            archive=archive,
            include_bridges=include_bridges,
            force=force,
            drain_timeout_s=drain_timeout_s,
            health_timeout_s=health_timeout_s,
            web_health_timeout_s=web_health_timeout_s,
        )
        if aborted is not None:
            return aborted

    activate_req = RootActivateRequest(
        release_id=archive.release_id,
        include_bridges=include_bridges,
        force=force,
        prune=prune,
        drain_timeout_s=0.0 if force else drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
    )
    return _activate_phase(targets, client, archive=archive, req=activate_req)


__all__ = [
    "FleetOperationResult",
    "HostOperationResult",
    "fleet_start",
    "fleet_status",
    "fleet_stop",
    "fleet_update",
]
