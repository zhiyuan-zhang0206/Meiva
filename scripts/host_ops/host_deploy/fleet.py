from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from services.agent_runner.host_deploy import (
    BundleArtifact,
    Clock,
    ComponentName,
    Monotonic,
    PeerControllerConfig,
    SignedReleaseAnnouncement,
    Sleep,
    StageRecord,
    StageRecorder,
    build_signed_announcement,
    deploy_target_via_peer,
    stage_release_artifacts,
    summarize_timings,
)

from .fleet_config import (
    ArchiveBuilder as ArchiveBuilder,
)
from .fleet_config import (
    ComponentRolloutResult as ComponentRolloutResult,
)
from .fleet_config import (
    FleetConfig as FleetConfig,
)
from .fleet_config import (
    FleetHostTarget as FleetHostTarget,
)
from .fleet_config import (
    FleetRolloutResult as FleetRolloutResult,
)
from .fleet_config import (
    HostRolloutResult as HostRolloutResult,
)
from .fleet_config import (
    Runner as Runner,
)
from .fleet_config import (
    TransportMode as TransportMode,
)
from .fleet_config import (
    default_archive_builder as default_archive_builder,
)
from .fleet_config import (
    default_runner as default_runner,
)
from .fleet_config import (
    load_fleet_config as load_fleet_config,
)
from .fleet_config import (
    load_peer_controller as load_peer_controller,
)
from .fleet_config import (
    skipped_web as _skipped_web,
)
from .fleet_ssh import deploy_ssh_host

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _parse_peer_component(raw: object, default_component: str) -> ComponentRolloutResult | None:
    if not is_object_dict(raw):
        return None
    rid = raw.get("release_id")
    prev = raw.get("previous_target")
    return ComponentRolloutResult(
        component=str(raw.get("component", default_component)),
        status=str(raw.get("status", "failed")),
        ok=bool(raw.get("ok", False)),
        release_id=rid if isinstance(rid, str) else None,
        previous_target=prev if isinstance(prev, str) else None,
        rolled_back=bool(raw.get("rolled_back", False)),
        message=str(raw.get("message", "")),
    )


def _deploy_peer_host(
    target: FleetHostTarget,
    *,
    peer_node: str,
    peer_url: str,
    release_id: str,
    sha: str,
    backend: bool,
    web: bool,
    artifacts: dict[ComponentName, BundleArtifact],
    controller: PeerControllerConfig,
    client: httpx.Client,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    force_rebuild: bool = False,
) -> HostRolloutResult:
    host_components: list[ComponentName] = []
    if backend:
        host_components.append("backend")
    if web and target.web_label is not None:
        host_components.append("web")

    if not host_components:
        return HostRolloutResult(
            target.name,
            target.ssh_target,
            ok=True,
            backend=None,
            web=_skipped_web("web_label is not configured"),
            message="ok",
        )

    host_artifacts: dict[ComponentName, BundleArtifact] = {
        comp: artifacts[comp] for comp in host_components
    }
    signed_ann = build_signed_announcement(
        controller=controller,
        release_id=release_id,
        commit_sha=sha,
        artifacts=host_artifacts,
        clock=clock,
        mint_nonce=mint_nonce,
    )
    host_rec = StageRecorder(
        release_id=release_id, leg="controller", clock=clock, monotonic=monotonic
    )
    try:
        with host_rec.stage("total_host", host=target.name):
            doc = _deploy_peer_host_via_peer(
                host_rec,
                target=target,
                peer_node=peer_node,
                peer_url=peer_url,
                controller=controller,
                client=client,
                signed_ann=signed_ann,
                force_rebuild=force_rebuild,
                clock=clock,
                monotonic=monotonic,
                sleep=sleep,
                mint_nonce=mint_nonce,
            )
    except Exception as exc:
        failed = ComponentRolloutResult(
            host_components[0],
            "failed",
            ok=False,
            release_id=release_id,
            message=str(exc),
        )
        return HostRolloutResult(
            target.name,
            target.ssh_target,
            ok=False,
            backend=failed if backend else None,
            web=_skipped_web("Skipped because peer deploy failed") if web else None,
            message=str(exc),
            stages=tuple(host_rec.stages()),
            timings=summarize_timings(host_rec.stages()),
        )

    stages = [*host_rec.stages(), *_target_stages(doc)]
    backend_res = _parse_peer_component(doc.get("backend"), "backend") if backend else None
    if not web:
        web_res = None
    elif target.web_label is None:
        web_res = _skipped_web("web_label is not configured")
    else:
        web_res = _parse_peer_component(doc.get("web"), "web")
    host_ok = bool(doc.get("ok", False)) and doc.get("status") == "active"
    return HostRolloutResult(
        target.name,
        target.ssh_target,
        ok=host_ok,
        backend=backend_res,
        web=web_res,
        message=str(doc.get("message", "ok" if host_ok else "peer deploy failed")),
        stages=tuple(stages),
        timings=summarize_timings(stages),
    )


def _target_stages(doc: dict[str, object]) -> list[StageRecord]:
    raw = doc.get("stages")
    return [dict(s) for s in raw if is_object_dict(s)] if is_object_list(raw) else []


def _deploy_peer_host_via_peer(
    host_rec: StageRecorder,
    *,
    target: FleetHostTarget,
    peer_node: str,
    peer_url: str,
    controller: PeerControllerConfig,
    client: httpx.Client,
    signed_ann: SignedReleaseAnnouncement,
    force_rebuild: bool,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
) -> dict[str, object]:
    return deploy_target_via_peer(
        client=client,
        controller=controller,
        target_node=peer_node,
        target_peer_url=peer_url,
        signed_announcement=signed_ann,
        drain_timeout_s=target.drain_timeout_s,
        health_timeout_s=target.health_timeout_s,
        web_health_timeout_s=target.web_health_timeout_s,
        force=target.force,
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        mint_nonce=mint_nonce,
        force_rebuild=force_rebuild,
        recorder=host_rec,
    )


def _plan_host(
    target: FleetHostTarget,
    *,
    release_id: str,
    backend: bool,
    web: bool,
    peer_url: str | None = None,
) -> HostRolloutResult:
    via = f" via peer ({peer_url})" if peer_url is not None else ""
    b_msg = f"Would deploy backend {release_id} to {target.host_home} ({target.host_label}){via}"
    backend_res = (
        ComponentRolloutResult("backend", "planned", ok=True, release_id=release_id, message=b_msg)
        if backend
        else None
    )
    if not web:
        web_res = None
    elif target.web_label is None:
        web_res = _skipped_web("web_label is not configured")
    else:
        w_msg = f"Would deploy web {release_id} to {target.host_home}/web ({target.web_label}){via}"
        web_res = ComponentRolloutResult(
            "web", "planned", ok=True, release_id=release_id, message=w_msg
        )
    return HostRolloutResult(
        target.name,
        target.ssh_target,
        ok=True,
        backend=backend_res,
        web=web_res,
        message="dry-run plan",
    )


def _select_validated_targets(
    config: FleetConfig, *, ref: str, target_names: Sequence[str] | None, backend: bool, web: bool
) -> tuple[str, list[FleetHostTarget]]:
    if not backend and not web:
        raise ValueError("At least one of backend or web must be enabled")
    if not config.hosts:
        raise ValueError("FleetConfig.hosts must not be empty")
    cleaned_ref = ref.strip()
    if not cleaned_ref:
        raise ValueError("ref must be non-empty")
    if target_names is None:
        return cleaned_ref, list(config.hosts.values())
    if not target_names:
        raise ValueError("target_names must not be empty when specified")
    if unknown := [name for name in target_names if name not in config.hosts]:
        raise ValueError(f"Unknown target host(s): {', '.join(unknown)}")
    return cleaned_ref, [config.hosts[name] for name in dict.fromkeys(target_names)]


def _resolve_git_sha(repo_path: Path, ref: str, runner: Runner) -> str:
    rc, out, err = runner(["git", "-C", str(repo_path), "rev-parse", ref], None)
    if rc != 0:
        detail = err.strip() or out.strip() or f"exit={rc}"
        raise RuntimeError(f"Failed to resolve git ref {ref!r}: {detail}")
    sha = out.strip()
    if not _HEX_SHA_RE.fullmatch(sha):
        raise ValueError(f"Expected 40-char hex SHA from git rev-parse {ref!r}, got {sha!r}")
    return sha.lower()


def _resolve_host_transports(
    selected: Sequence[FleetHostTarget],
    *,
    transport: TransportMode,
    controller: PeerControllerConfig | None,
) -> list[tuple[FleetHostTarget, Literal["peer", "ssh"], str, str | None]]:
    plan: list[tuple[FleetHostTarget, Literal["peer", "ssh"], str, str | None]] = []
    for target in selected:
        peer_node = target.node_name or target.name
        peer_url = target.peer_url or (
            controller.endpoints.get(peer_node)
            if controller is not None and controller.endpoints is not None
            else None
        )
        if transport == "ssh":
            plan.append((target, "ssh", peer_node, None))
        elif transport == "peer":
            if controller is None or peer_url is None:
                raise ValueError(
                    f"Peer transport requested for {target.name!r} without controller or peer endpoint"
                )
            plan.append((target, "peer", peer_node, peer_url))
        else:
            mode: Literal["peer", "ssh"] = (
                "peer" if (controller is not None and peer_url is not None) else "ssh"
            )
            plan.append((target, mode, peer_node, peer_url if mode == "peer" else None))
    return plan


def _stage_peer_artifacts(
    *,
    peer_targets: Sequence[tuple[FleetHostTarget, Literal["peer", "ssh"], str, str | None]],
    eff_controller: PeerControllerConfig | None,
    repo_path: Path,
    sha: str,
    release_id: str,
    backend: bool,
    web: bool,
    archive_builder: ArchiveBuilder,
    clock: Clock,
    recorder: StageRecorder | None = None,
) -> dict[ComponentName, BundleArtifact]:
    if not peer_targets:
        return {}
    if eff_controller is None:
        raise ValueError("Peer controller config is required for peer transport")
    needed: list[ComponentName] = []
    if backend:
        needed.append("backend")
    if web and any(t.web_label is not None for t, _, _, _ in peer_targets):
        needed.append("web")
    if not needed:
        return {}
    return stage_release_artifacts(
        artifacts_root=eff_controller.host_home / "state" / "deploy-artifacts",
        release_id=release_id,
        commit_sha=sha,
        repo_path=repo_path,
        components=needed,
        archive_builder=archive_builder,
        clock=clock,
        recorder=recorder,
    )


def _submit_host_rollout(
    pool: ThreadPoolExecutor,
    entry: tuple[FleetHostTarget, Literal["peer", "ssh"], str, str | None],
    *,
    release_id: str,
    sha: str,
    backend: bool,
    web: bool,
    artifacts: dict[ComponentName, BundleArtifact],
    eff_controller: PeerControllerConfig | None,
    active_client: httpx.Client | None,
    backend_archive: bytes,
    web_archive: bytes,
    runner: Runner,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    force_rebuild: bool,
) -> Future[HostRolloutResult]:
    target, mode, peer_node, peer_url = entry
    if mode != "peer":
        return pool.submit(
            deploy_ssh_host,
            target,
            release_id=release_id,
            backend=backend,
            web=web,
            backend_archive=backend_archive,
            web_archive=web_archive,
            runner=runner,
        )
    if eff_controller is None or peer_url is None or active_client is None:
        raise ValueError(f"Missing peer configuration for {target.name!r}")
    return pool.submit(
        _deploy_peer_host,
        target,
        peer_node=peer_node,
        peer_url=peer_url,
        release_id=release_id,
        sha=sha,
        backend=backend,
        web=web,
        artifacts=artifacts,
        controller=eff_controller,
        client=active_client,
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        mint_nonce=mint_nonce,
        force_rebuild=force_rebuild,
    )


def _build_ssh_archives(
    ssh_targets: Sequence[tuple[FleetHostTarget, Literal["peer", "ssh"], str, str | None]],
    *,
    repo_path: Path,
    sha: str,
    backend: bool,
    web: bool,
    archive_builder: ArchiveBuilder,
) -> tuple[bytes, bytes]:
    if not ssh_targets:
        return b"", b""
    backend_archive = archive_builder(repo_path, sha, None) if backend else b""
    needs_web = web and any(t.web_label is not None for t, _, _, _ in ssh_targets)
    web_archive = archive_builder(repo_path, sha, "ui/web") if needs_web else b""
    return backend_archive, web_archive


def _execute_fleet_rollout(
    *,
    host_plan: Sequence[tuple[FleetHostTarget, Literal["peer", "ssh"], str, str | None]],
    repo_path: Path,
    sha: str,
    release_id: str,
    backend: bool,
    web: bool,
    eff_controller: PeerControllerConfig | None,
    archive_builder: ArchiveBuilder,
    runner: Runner,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    peer_client: httpx.Client | None,
    force_rebuild: bool,
    recorder: StageRecorder,
) -> tuple[HostRolloutResult, ...]:
    peer_targets = [item for item in host_plan if item[1] == "peer"]
    ssh_targets = [item for item in host_plan if item[1] == "ssh"]
    artifacts = _stage_peer_artifacts(
        peer_targets=peer_targets,
        eff_controller=eff_controller,
        repo_path=repo_path,
        sha=sha,
        release_id=release_id,
        backend=backend,
        web=web,
        archive_builder=archive_builder,
        clock=clock,
        recorder=recorder,
    )
    backend_archive, web_archive = _build_ssh_archives(
        ssh_targets,
        repo_path=repo_path,
        sha=sha,
        backend=backend,
        web=web,
        archive_builder=archive_builder,
    )
    client_ctx = httpx.Client(trust_env=False) if (peer_client is None and peer_targets) else None
    active_client = client_ctx if client_ctx is not None else peer_client
    try:
        with ThreadPoolExecutor(max_workers=len(host_plan)) as pool:
            futures = [
                _submit_host_rollout(
                    pool,
                    entry,
                    release_id=release_id,
                    sha=sha,
                    backend=backend,
                    web=web,
                    artifacts=artifacts,
                    eff_controller=eff_controller,
                    active_client=active_client,
                    backend_archive=backend_archive,
                    web_archive=web_archive,
                    runner=runner,
                    clock=clock,
                    monotonic=monotonic,
                    sleep=sleep,
                    mint_nonce=mint_nonce,
                    force_rebuild=force_rebuild,
                )
                for entry in host_plan
            ]
            return tuple(f.result() for f in futures)
    finally:
        if client_ctx is not None:
            client_ctx.close()


def _resolve_controller(
    config: FleetConfig,
    *,
    controller: PeerControllerConfig | None,
    controller_home: Path | None,
    owner_uid: int | None,
    dry_run: bool,
) -> PeerControllerConfig | None:
    if controller is not None or dry_run:
        return controller
    raw = (
        controller_home
        if controller_home is not None
        else (None if config.controller_home is None else Path(config.controller_home))
    )
    if raw is None:
        return None
    if owner_uid is None:
        raise ValueError("owner_uid is required when loading controller_home")
    return load_peer_controller(raw, owner_uid=owner_uid)


def deploy_fleet(
    config: FleetConfig,
    *,
    repo_path: Path,
    ref: str = "origin/main",
    target_names: Sequence[str] | None = None,
    backend: bool = True,
    web: bool = True,
    dry_run: bool = False,
    transport: TransportMode = "auto",
    controller: PeerControllerConfig | None = None,
    controller_home: Path | None = None,
    owner_uid: int | None = None,
    runner: Runner = default_runner,
    clock: Clock | None = None,
    monotonic: Monotonic | None = None,
    sleep: Sleep | None = None,
    mint_nonce: Callable[[], str] | None = None,
    archive_builder: ArchiveBuilder = default_archive_builder,
    peer_client: httpx.Client | None = None,
    force_rebuild: bool = False,
) -> FleetRolloutResult:
    cleaned_ref, selected = _select_validated_targets(
        config, ref=ref, target_names=target_names, backend=backend, web=web
    )
    eff_clock: Clock = (lambda: datetime.now(UTC)) if clock is None else clock
    _ = eff_clock()
    eff_controller = _resolve_controller(
        config,
        controller=controller,
        controller_home=controller_home,
        owner_uid=owner_uid,
        dry_run=dry_run,
    )
    host_plan = _resolve_host_transports(selected, transport=transport, controller=eff_controller)
    eff_monotonic: Monotonic = time.monotonic if monotonic is None else monotonic
    sha_started = eff_monotonic()
    sha = _resolve_git_sha(repo_path, cleaned_ref, runner)
    git_sha_s = eff_monotonic() - sha_started
    release_id = f"rel-{sha[:10]}"
    recorder = StageRecorder(
        release_id=release_id,
        leg="controller",
        clock=eff_clock,
        monotonic=eff_monotonic,
        status_path=None
        if eff_controller is None
        else eff_controller.host_home / "state" / "deploy-runs" / f"{release_id}.controller.json",
    )
    recorder.add("git_sha", duration_s=git_sha_s)

    if dry_run:
        planned = tuple(
            _plan_host(t, release_id=release_id, backend=backend, web=web, peer_url=p_url)
            for t, _mode, _pnode, p_url in host_plan
        )
        msg = f"Planned fleet rollout {release_id} for {len(planned)} host(s)"
        return FleetRolloutResult(
            cleaned_ref, sha, release_id, dry_run=True, ok=True, hosts=planned, message=msg
        )

    host_results = _execute_fleet_rollout(
        host_plan=host_plan,
        repo_path=repo_path,
        sha=sha,
        release_id=release_id,
        backend=backend,
        web=web,
        eff_controller=eff_controller,
        archive_builder=archive_builder,
        runner=runner,
        clock=eff_clock,
        monotonic=eff_monotonic,
        sleep=time.sleep if sleep is None else sleep,
        mint_nonce=(lambda: secrets.token_hex(16)) if mint_nonce is None else mint_nonce,
        peer_client=peer_client,
        force_rebuild=force_rebuild,
        recorder=recorder,
    )
    controller_timings = _controller_timings(recorder.stages())
    _persist_controller_record(recorder, host_results)
    all_ok = all(item.ok for item in host_results)
    summary = (
        f"Fleet rollout {release_id} succeeded on {len(host_results)} host(s)"
        if all_ok
        else f"Fleet rollout {release_id} failed on one or more host(s)"
    )
    return FleetRolloutResult(
        cleaned_ref,
        sha,
        release_id,
        dry_run=False,
        ok=all_ok,
        hosts=host_results,
        message=summary,
        controller_timings=controller_timings,
    )


def _controller_timings(stages: list[StageRecord]) -> dict[str, float]:
    """``git_sha_s``, ``archive_stage_s`` and the archive byte counts of this rollout."""
    timings = summarize_timings(stages)
    for stage in stages:
        meta = stage.get("meta")
        if stage.get("name") == "archive_stage" and is_object_dict(meta):
            for key in ("backend_bytes", "web_bytes"):
                value = meta.get(key)
                if isinstance(value, int | float):
                    timings[key] = float(value)
    return timings


def _persist_controller_record(
    recorder: StageRecorder, host_results: Sequence[HostRolloutResult]
) -> None:
    """Write controller and per-host controller stages next to the controller's run records."""
    stages = recorder.stages()
    for host in host_results:
        stages.extend(s for s in host.stages if s.get("leg") == "controller")
    with suppress(OSError):
        recorder.flush(stages=stages)
