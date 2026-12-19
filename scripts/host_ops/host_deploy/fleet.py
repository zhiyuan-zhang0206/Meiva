"""Peer fleet update to one unified release.

Prepare every selected host, then activate every host. A host whose update fails stays where it
stopped: the controller reports each host's state and never sends a restore command.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.native_process.code_version import first_parent_count
from base.native_process.loaded_commit import ReleaseRecord
from services.agent_runner.host_deploy import (
    Clock,
    Monotonic,
    PeerControllerConfig,
    SignedReleaseAnnouncement,
    Sleep,
    StageRecord,
    StageRecorder,
    activate_and_wait_via_peer,
    build_signed_announcement,
    prepare_target_via_peer,
    stage_release_artifacts,
    status_via_peer,
    summarize_timings,
)
from services.agent_runner.host_deploy.fs_ops import default_run_subprocess, read_symlink_target
from services.agent_runner.host_deploy.git_store import StagedBundles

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
    default_runner as default_runner,
)
from .fleet_config import (
    load_fleet_config as load_fleet_config,
)
from .fleet_config import (
    load_peer_controller as load_peer_controller,
)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

BundleStager = Callable[[PeerControllerConfig, Path, str, str, str | None], StagedBundles]
PrepareFn = Callable[..., dict[str, object]]
ActivateFn = Callable[..., dict[str, object]]
StatusFn = Callable[..., dict[str, object]]


def default_bundle_stager(
    controller: PeerControllerConfig,
    repo_path: Path,
    release_id: str,
    sha: str,
    base_release_id: str | None,
) -> StagedBundles:
    """Store the release commit in the controller's `deploy.git` and write its bundles."""
    done = default_run_subprocess(
        ["git", "-C", str(repo_path), "show", "-s", "--format=%cI", sha], None
    )
    committed = (
        datetime.fromisoformat(done[1].strip()).astimezone(UTC).isoformat()
        if done[0] == 0 and done[1].strip()
        else datetime.now(UTC).isoformat()
    )
    record = ReleaseRecord(
        commit=sha, code_version=first_parent_count(repo_path, sha), committed_at=committed
    )
    return stage_release_artifacts(
        artifacts_root=controller.host_home / "state" / "deploy-artifacts",
        controller_home=controller.host_home,
        release_id=release_id,
        commit_sha=sha,
        repo_path=repo_path,
        release_record=record,
        base_release_id=base_release_id,
        run=default_run_subprocess,
    )


def _select_targets(
    config: FleetConfig, *, ref: str, target_names: Sequence[str] | None
) -> tuple[str, list[FleetHostTarget]]:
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


def _peer_url(target: FleetHostTarget, controller: PeerControllerConfig | None) -> str | None:
    node = target.node_name or target.name
    if target.peer_url is not None:
        return target.peer_url
    if controller is not None and controller.endpoints is not None:
        return controller.endpoints.get(node)
    return None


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


def _str_tuple(raw: object) -> tuple[str, ...]:
    return tuple(x for x in raw if isinstance(x, str)) if is_object_list(raw) else ()


def _seconds(raw: object) -> float | None:
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None


def _target_stages(doc: dict[str, object]) -> list[StageRecord]:
    raw = doc.get("stages")
    return [dict(s) for s in raw if is_object_dict(s)] if is_object_list(raw) else []


def _plan_host(
    target: FleetHostTarget, *, release_id: str, peer_url: str | None
) -> HostRolloutResult:
    via = f" via peer ({peer_url})" if peer_url is not None else ""
    return HostRolloutResult(
        target.name,
        ok=True,
        message=f"Would deploy {release_id} to {target.name}{via}",
    )


def _failed(
    target: FleetHostTarget,
    message: str,
    rec: StageRecorder | None = None,
    phase_s: dict[str, float] | None = None,
) -> HostRolloutResult:
    stages = [] if rec is None else rec.stages()
    return HostRolloutResult(
        target.name,
        ok=False,
        message=message,
        stages=tuple(stages),
        timings=summarize_timings(stages),
        outcome="failed",
        phase_s=dict(phase_s or {}),
    )


class _HostRun:
    """Per-host state carried across the prepare and activate phases."""

    def __init__(self, target: FleetHostTarget, peer_host: str, peer_url: str, rec: StageRecorder):
        self.target, self.peer_host, self.peer_url, self.rec = target, peer_host, peer_url, rec
        self.signed: SignedReleaseAnnouncement | None = None
        self.prepared: dict[str, object] = {}
        self.final: dict[str, object] | None = None
        self.error: str | None = None
        self.phase_s: dict[str, float] = {}


@dataclass(frozen=True, slots=True)
class _Ctx:
    client: httpx.Client
    controller: PeerControllerConfig
    release_id: str
    sha: str
    bundles: StagedBundles
    base_release_id: str | None
    clock: Clock
    monotonic: Monotonic
    sleep: Sleep
    nonce: Callable[[], str]
    force_rebuild: bool
    prepare_fn: PrepareFn
    activate_fn: ActivateFn
    status_fn: StatusFn


def _timed(run: _HostRun, phase: str, ctx: _Ctx, step: Callable[[], None]) -> None:
    started = ctx.monotonic()
    try:
        step()
    except Exception as exc:
        run.error = str(exc)
    finally:
        run.phase_s[phase] = round(ctx.monotonic() - started, 3)


def _prepare(run: _HostRun, ctx: _Ctx) -> None:
    run.signed = build_signed_announcement(
        controller=ctx.controller,
        release_id=ctx.release_id,
        commit_sha=ctx.sha,
        bundles=ctx.bundles,
        base_release_id=ctx.base_release_id,
        clock=ctx.clock,
        mint_nonce=ctx.nonce,
    )
    signed = run.signed

    def step() -> None:
        run.prepared = ctx.prepare_fn(
            client=ctx.client,
            controller=ctx.controller,
            target_node=run.peer_host,
            target_peer_url=run.peer_url,
            signed_announcement=signed,
            force_rebuild=ctx.force_rebuild,
            recorder=run.rec,
        )

    _timed(run, "prepare", ctx, step)


def _activate(run: _HostRun, ctx: _Ctx) -> None:
    def step() -> None:
        run.final = ctx.activate_fn(
            client=ctx.client,
            controller=ctx.controller,
            target_node=run.peer_host,
            target_peer_url=run.peer_url,
            release_id=ctx.release_id,
            drain_timeout_s=run.target.drain_timeout_s,
            health_timeout_s=run.target.health_timeout_s,
            web_health_timeout_s=run.target.web_health_timeout_s,
            force=run.target.force,
            clock=ctx.clock,
            monotonic=ctx.monotonic,
            sleep=ctx.sleep,
            mint_nonce=ctx.nonce,
            recorder=run.rec,
        )

    _timed(run, "activate", ctx, step)


def _confirm(run: _HostRun, ctx: _Ctx) -> None:
    """Read the host's own report when the activation poll ended without one."""

    def step() -> None:
        run.final = ctx.status_fn(
            client=ctx.client,
            controller=ctx.controller,
            target_host=run.peer_host,
            target_peer_url=run.peer_url,
            release_id=ctx.release_id,
            clock=ctx.clock,
            mint_nonce=ctx.nonce,
        )

    _timed(run, "status", ctx, step)


def _points_to(doc: dict[str, object], release_id: str) -> bool:
    current = doc.get("current_target")
    return isinstance(current, str) and Path(current).name == release_id


def _updated(run: _HostRun, release_id: str) -> bool:
    doc = run.final
    return (
        doc is not None
        and doc.get("status") == "active"
        and doc.get("ok") is True
        and _points_to(doc, release_id)
    )


def _each(runs: Sequence[_HostRun], step: Callable[[_HostRun], None]) -> None:
    if not runs:
        return
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        for fut in [pool.submit(step, r) for r in runs]:
            fut.result()


def _two_phase(runs: Sequence[_HostRun], ctx: _Ctx) -> tuple[list[HostRolloutResult], float, float]:
    """Prepare every host, then activate every host; a failed host is reported, never undone."""
    started = ctx.monotonic()
    _each(runs, lambda r: _prepare(r, ctx))
    prepare_wall_s = ctx.monotonic() - started
    if any(r.error is not None for r in runs):
        failed = [
            _failed(
                r.target,
                f"prepare failed: {r.error}"
                if r.error is not None
                else "not activated: another host failed prepare",
                r.rec,
                r.phase_s,
            )
            for r in runs
        ]
        return failed, prepare_wall_s, 0.0
    started = ctx.monotonic()
    _each(runs, lambda r: _activate(r, ctx))
    _each([r for r in runs if r.final is None], lambda r: _confirm(r, ctx))
    activate_wall_s = ctx.monotonic() - started
    return (
        [_host_result(r, release_id=ctx.release_id) for r in runs],
        prepare_wall_s,
        activate_wall_s,
    )


def deploy_fleet(
    config: FleetConfig,
    *,
    repo_path: Path,
    ref: str = "origin/main",
    target_names: Sequence[str] | None = None,
    dry_run: bool = False,
    controller: PeerControllerConfig | None = None,
    controller_home: Path | None = None,
    owner_uid: int | None = None,
    runner: Runner = default_runner,
    clock: Clock | None = None,
    monotonic: Monotonic | None = None,
    sleep: Sleep | None = None,
    mint_nonce: Callable[[], str] | None = None,
    peer_client: httpx.Client | None = None,
    force_rebuild: bool = False,
    stage_bundles: BundleStager = default_bundle_stager,
    prepare_fn: PrepareFn = prepare_target_via_peer,
    activate_fn: ActivateFn = activate_and_wait_via_peer,
    status_fn: StatusFn = status_via_peer,
) -> FleetRolloutResult:
    cleaned_ref, selected = _select_targets(config, ref=ref, target_names=target_names)
    eff_clock: Clock = (lambda: datetime.now(UTC)) if clock is None else clock
    eff_mono: Monotonic = time.monotonic if monotonic is None else monotonic
    eff_sleep: Sleep = time.sleep if sleep is None else sleep
    nonce: Callable[[], str] = (lambda: secrets.token_hex(16)) if mint_nonce is None else mint_nonce
    fleet_started = eff_mono()
    eff_controller = _resolve_controller(
        config,
        controller=controller,
        controller_home=controller_home,
        owner_uid=owner_uid,
        dry_run=dry_run,
    )
    sha_started = eff_mono()
    sha = _resolve_git_sha(repo_path, cleaned_ref, runner)
    git_sha_s = eff_mono() - sha_started
    release_id = f"rel-{sha[:10]}"
    if dry_run:
        planned = tuple(
            _plan_host(t, release_id=release_id, peer_url=_peer_url(t, eff_controller))
            for t in selected
        )
        msg = f"Planned fleet rollout {release_id} for {len(planned)} host(s)"
        return FleetRolloutResult(
            cleaned_ref, sha, release_id, dry_run=True, ok=True, hosts=planned, message=msg
        )
    return _rollout(
        selected,
        eff_controller,
        repo_path=repo_path,
        ref=cleaned_ref,
        sha=sha,
        git_sha_s=git_sha_s,
        fleet_started=fleet_started,
        env=_Env(eff_clock, eff_mono, eff_sleep, nonce),
        peer_client=peer_client,
        force_rebuild=force_rebuild,
        stage_bundles=stage_bundles,
        steps=(prepare_fn, activate_fn, status_fn),
    )


@dataclass(frozen=True, slots=True)
class _Env:
    clock: Clock
    monotonic: Monotonic
    sleep: Sleep
    nonce: Callable[[], str]


def _rollout(
    selected: Sequence[FleetHostTarget],
    eff_controller: PeerControllerConfig | None,
    *,
    repo_path: Path,
    ref: str,
    sha: str,
    git_sha_s: float,
    fleet_started: float,
    env: _Env,
    peer_client: httpx.Client | None,
    force_rebuild: bool,
    stage_bundles: BundleStager,
    steps: tuple[PrepareFn, ActivateFn, StatusFn],
) -> FleetRolloutResult:
    cleaned_ref = ref
    release_id = f"rel-{sha[:10]}"
    eff_clock, eff_mono, eff_sleep, nonce = env.clock, env.monotonic, env.sleep, env.nonce
    if eff_controller is None:
        raise ValueError("Peer controller config is required for a fleet rollout")
    missing = [t.name for t in selected if _peer_url(t, eff_controller) is None]
    if missing:
        raise ValueError(f"No peer endpoint for host(s): {', '.join(missing)}")

    recorder = StageRecorder(
        release_id=release_id,
        leg="controller",
        clock=eff_clock,
        monotonic=eff_mono,
        status_path=eff_controller.host_home
        / "state"
        / "deploy-runs"
        / f"{release_id}.controller.json",
    )
    recorder.add("git_sha", duration_s=git_sha_s)
    current = read_symlink_target(eff_controller.host_home / "current")
    base_release_id = None if current is None else current.name
    stage_started = eff_mono()
    bundles = stage_bundles(eff_controller, repo_path, release_id, sha, base_release_id)
    bundle_stage_s = eff_mono() - stage_started
    recorder.add("bundle_stage", duration_s=bundle_stage_s)

    owns_client = peer_client is None
    client = httpx.Client(trust_env=False) if peer_client is None else peer_client
    runs = [
        _HostRun(
            t,
            t.node_name or t.name,
            _peer_url(t, eff_controller) or "",
            StageRecorder(
                release_id=release_id, leg="controller", clock=eff_clock, monotonic=eff_mono
            ),
        )
        for t in selected
    ]

    ctx = _Ctx(
        client=client,
        controller=eff_controller,
        release_id=release_id,
        sha=sha,
        bundles=bundles,
        base_release_id=base_release_id,
        clock=eff_clock,
        monotonic=eff_mono,
        sleep=eff_sleep,
        nonce=nonce,
        force_rebuild=force_rebuild,
        prepare_fn=steps[0],
        activate_fn=steps[1],
        status_fn=steps[2],
    )
    try:
        hosts, prepare_wall_s, activate_wall_s = _two_phase(runs, ctx)
    finally:
        if owns_client:
            client.close()

    return _finish(
        recorder,
        hosts,
        bundles,
        ref=cleaned_ref,
        sha=sha,
        release_id=release_id,
        timings={
            "git_sha_s": git_sha_s,
            "bundle_stage_s": bundle_stage_s,
            "prepare_wall_s": prepare_wall_s,
            "activate_wall_s": activate_wall_s,
            "fleet_wall_s": eff_mono() - fleet_started,
        },
    )


def _finish(
    recorder: StageRecorder,
    hosts: Sequence[HostRolloutResult],
    bundles: StagedBundles,
    *,
    ref: str,
    sha: str,
    release_id: str,
    timings: dict[str, float],
) -> FleetRolloutResult:
    """Assemble the fleet result; ``fleet_wall_s`` arrives pre-measured, never a per-host sum."""
    timings["full_bytes"] = float(bundles.full.size_bytes)
    timings["delta_bytes"] = 0.0 if bundles.delta is None else float(bundles.delta.size_bytes)
    stages = recorder.stages()
    for host in hosts:
        stages.extend(s for s in host.stages if s.get("leg") == "controller")
    with suppress(OSError):
        recorder.flush(stages=stages)
    all_ok = bool(hosts) and all(h.ok for h in hosts)
    if all_ok:
        summary = f"Fleet update {release_id} succeeded on {len(hosts)} host(s)"
    else:
        summary = _incomplete_summary(hosts, release_id)
    return FleetRolloutResult(
        ref,
        sha,
        release_id,
        dry_run=False,
        ok=all_ok,
        hosts=tuple(hosts),
        message=summary,
        controller_timings=timings,
    )


def _incomplete_summary(hosts: Sequence[HostRolloutResult], release_id: str) -> str:
    updated = [h.name for h in hosts if h.ok]
    failed = [f"{h.name} ({h.message})" for h in hosts if h.outcome == "failed"]
    unconfirmed = [h.name for h in hosts if h.outcome not in {"ok", "failed"}]
    parts = [
        f"FLEET UPDATE INCOMPLETE: {release_id} is active on {', '.join(updated) or 'no host'}"
    ]
    if failed:
        parts.append(f"FAILED on {'; '.join(failed)}")
    if unconfirmed:
        parts.append(f"state not confirmed: {', '.join(unconfirmed)}")
    parts.append("No rollback is performed; each host stays where it stopped")
    return "; ".join(parts)


def _outcome(run: _HostRun, release_id: str) -> str:
    if _updated(run, release_id):
        return "ok"
    if run.final is None:
        return "unreachable or unconfirmed"
    return "failed" if run.final.get("status") == "failed" else "unconfirmed"


def _target_or_none(doc: dict[str, object], key: str) -> str | None:
    value = doc.get(key)
    return value if isinstance(value, str) else None


def _host_result(run: _HostRun, *, release_id: str) -> HostRolloutResult:
    doc = run.final or {}
    stages = [*run.rec.stages(), *_target_stages(run.prepared), *_target_stages(doc)]
    outcome = _outcome(run, release_id)
    message = str(doc.get("message") or outcome)
    if run.error is not None:
        message = f"{message} ({run.error})" if doc.get("message") else run.error
    return HostRolloutResult(
        run.target.name,
        ok=outcome == "ok",
        message=message,
        restarted_services=_str_tuple(doc.get("restarted_services")),
        skipped_services=_str_tuple(doc.get("skipped_services")),
        bundle_kind=str(kind) if isinstance(kind := run.prepared.get("bundle_kind"), str) else None,
        cache_hits=_str_tuple(run.prepared.get("cache_hits")),
        host_downtime_external_s=_seconds(doc.get("host_downtime_external_s")),
        host_downtime_internal_s=_seconds(doc.get("host_downtime_internal_s")),
        stages=tuple(stages),
        timings=summarize_timings(stages),
        outcome=outcome,
        phase_s=dict(run.phase_s),
        current_target=_target_or_none(doc, "current_target"),
        previous_target=_target_or_none(doc, "previous_target"),
        failed_service=_target_or_none(doc, "failed_service"),
        quiesced=doc.get("quiesced") is True,
    )
