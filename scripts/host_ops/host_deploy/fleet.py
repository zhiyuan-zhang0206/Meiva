"""Peer fleet rollout of one unified release.

Prepare and activate every selected host, then check live readiness before ordering
commit or rollback. A fleet commit is confirmed only after every host reports the
target active. Only then may hosts prune. Rollback restores code, not databases.
"""

from __future__ import annotations

import re
import secrets
import shlex
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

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
    decide_via_peer,
    prepare_target_via_peer,
    stage_release_artifacts,
    status_via_peer,
    summarize_timings,
)
from services.agent_runner.host_deploy.contracts import fleet_commit_ready, rollback_run_id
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
DecideFn = Callable[..., dict[str, object]]
StatusFn = Callable[..., dict[str, object]]
FleetCommand = Literal["commit", "rollback", "rollback_committed", "prune"]
SplitOutcome = Literal["split", "recovered"] | None

# A host waits for the fleet decision from the moment it is healthy; the slowest host may still be
# draining, restarting and passing its health checks then, so the wait covers that and a margin.
COMMIT_MARGIN_S = 120.0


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
    """Per-host state carried across the prepare, activate and decide phases."""

    def __init__(self, target: FleetHostTarget, peer_host: str, peer_url: str, rec: StageRecorder):
        self.target, self.peer_host, self.peer_url, self.rec = target, peer_host, peer_url, rec
        self.signed: SignedReleaseAnnouncement | None = None
        self.prepared: dict[str, object] = {}
        self.live: dict[str, object] | None = None
        self.decided: dict[str, object] | None = None
        self.prune_error: str | None = None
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
    decide_fn: DecideFn
    status_fn: StatusFn
    commit_timeout_s: float


def commit_timeout_for(targets: Sequence[FleetHostTarget]) -> float:
    """How long a healthy host waits for the decision: the slowest host's whole activation, plus
    `COMMIT_MARGIN_S`."""
    slowest = max(t.drain_timeout_s + t.health_timeout_s + t.web_health_timeout_s for t in targets)
    return slowest + COMMIT_MARGIN_S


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
        _ = ctx.activate_fn(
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
            commit_timeout_s=ctx.commit_timeout_s,
        )

    _timed(run, "activate", ctx, step)


def _read_peer_status(
    run: _HostRun, ctx: _Ctx, *, release_id: str | None = None
) -> dict[str, object]:
    return ctx.status_fn(
        client=ctx.client,
        controller=ctx.controller,
        target_host=run.peer_host,
        target_peer_url=run.peer_url,
        release_id=ctx.release_id if release_id is None else release_id,
        clock=ctx.clock,
        mint_nonce=ctx.nonce,
    )


def _refresh_readiness(run: _HostRun, ctx: _Ctx) -> None:
    def step() -> None:
        run.live = _read_peer_status(run, ctx)

    _timed(run, "readiness", ctx, step)


def _command(run: _HostRun, ctx: _Ctx, decision: FleetCommand) -> dict[str, object]:
    return ctx.decide_fn(
        client=ctx.client,
        controller=ctx.controller,
        target_host=run.peer_host,
        target_peer_url=run.peer_url,
        release_id=ctx.release_id,
        decision=decision,
        budget_s=ctx.commit_timeout_s,
        clock=ctx.clock,
        monotonic=ctx.monotonic,
        sleep=ctx.sleep,
        mint_nonce=ctx.nonce,
        recorder=run.rec,
        drain_timeout_s=run.target.drain_timeout_s,
        health_timeout_s=run.target.health_timeout_s,
        web_health_timeout_s=run.target.web_health_timeout_s,
    )


def _decide(run: _HostRun, ctx: _Ctx, decision: Literal["commit", "rollback"]) -> None:
    def step() -> None:
        run.error = None
        try:
            run.decided = _command(run, ctx, decision)
        except Exception as exc:
            # A lost response says nothing about whether the host acted.
            try:
                run.decided = _read_peer_status(run, ctx)
            except Exception as status_error:
                raise RuntimeError(
                    f"{decision}: {exc}; final status: {status_error}"
                ) from status_error

    _timed(run, decision, ctx, step)


def _prune(run: _HostRun, ctx: _Ctx) -> None:
    try:
        _ = _command(run, ctx, "prune")
    except Exception as exc:
        run.prune_error = str(exc)


def _points_to(doc: dict[str, object], release_id: str) -> bool:
    current = doc.get("current_target")
    return isinstance(current, str) and Path(current).name == release_id


def _committed(run: _HostRun, release_id: str) -> bool:
    doc = run.decided
    return (
        doc is not None
        and doc.get("status") == "active"
        and doc.get("ok") is True
        and _points_to(doc, release_id)
    )


def _restored(run: _HostRun) -> bool:
    """A completed rollback verifies Web when Web was one of the restarted services."""
    previous = (run.live or {}).get("previous_target")
    doc = run.decided or {}
    return (
        isinstance(previous, str)
        and doc.get("current_target") == previous
        and doc.get("status") == "rolled_back"
        and "web" in _str_tuple(doc.get("restarted_services"))
    )


def _restore_committed(run: _HostRun, ctx: _Ctx) -> None:
    def step() -> None:
        _ = _command(run, ctx, "rollback_committed")

    _timed(run, "rollback_committed", ctx, step)


def _read_recovery_status(run: _HostRun, ctx: _Ctx, *, attempted: bool) -> None:
    def step() -> None:
        if attempted:
            try:
                run.decided = _read_peer_status(
                    run, ctx, release_id=rollback_run_id(ctx.release_id)
                )
                return
            except Exception as exc:
                # A rejected or undelivered request can leave no rollback run on this host.
                run.error = run.error or f"rollback status: {exc}"
        run.decided = _read_peer_status(run, ctx)

    run.decided = None
    _timed(run, "recovery_status", ctx, step)


def _did_not_commit(run: _HostRun, release_id: str) -> bool:
    doc = run.decided or {}
    status = doc.get("status")
    return status in {"failed", "rolled_back", "rolled_back_manual", "staged"} or (
        status == "active"
        and isinstance(doc.get("current_target"), str)
        and not _points_to(doc, release_id)
    )


def _recover_split(runs: Sequence[_HostRun], ctx: _Ctx) -> SplitOutcome:
    committed = [r for r in runs if _committed(r, ctx.release_id)]
    if len(committed) == len(runs):
        _each(runs, lambda r: _prune(r, ctx))
        return None
    if not committed or not any(_did_not_commit(r, ctx.release_id) for r in runs):
        return "split"

    _each(committed, lambda r: _restore_committed(r, ctx))
    _each(runs, lambda r: _read_recovery_status(r, ctx, attempted=r in committed))
    return "recovered" if all(_restored(r) for r in runs) else "split"


def _each(runs: Sequence[_HostRun], step: Callable[[_HostRun], None]) -> None:
    if not runs:
        return
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        for fut in [pool.submit(step, r) for r in runs]:
            fut.result()


def _three_phase(
    runs: Sequence[_HostRun], ctx: _Ctx
) -> tuple[list[HostRolloutResult], float, float, SplitOutcome]:
    """Decide from current readiness and check the outcome before authorizing cleanup."""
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
        return failed, prepare_wall_s, 0.0, None
    started = ctx.monotonic()
    _each(runs, lambda r: _activate(r, ctx))
    _each(runs, lambda r: _refresh_readiness(r, ctx))
    ready = all(
        r.live is not None and fleet_commit_ready(r.live) and _points_to(r.live, ctx.release_id)
        for r in runs
    )
    decision: Literal["commit", "rollback"] = "commit" if ready else "rollback"
    _each(runs, lambda r: _decide(r, ctx, decision))
    split = _recover_split(runs, ctx) if decision == "commit" else None
    activate_wall_s = ctx.monotonic() - started
    hosts = [_host_result(r, release_id=ctx.release_id, split=split) for r in runs]
    return hosts, prepare_wall_s, activate_wall_s, split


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
    decide_fn: DecideFn = decide_via_peer,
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
        steps=(prepare_fn, activate_fn, decide_fn, status_fn),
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
    steps: tuple[PrepareFn, ActivateFn, DecideFn, StatusFn],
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
        decide_fn=steps[2],
        status_fn=steps[3],
        commit_timeout_s=commit_timeout_for(selected),
    )
    try:
        hosts, prepare_wall_s, activate_wall_s, split = _three_phase(runs, ctx)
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
        split=split,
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
    split: SplitOutcome,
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
    all_ok = split is None and bool(hosts) and all(h.ok for h in hosts)
    if split == "recovered":
        summary = (
            f"FLEET ROLLED BACK AFTER SPLIT: every host restored its previous release "
            f"and passed Web acceptance after the partial commit of {release_id}."
        )
    elif split == "split":
        summary = (
            f"FLEET SPLIT: commit of {release_id} was not confirmed on every host. "
            "Reconcile host states before another deployment. Run the recovery commands on the "
            "named host. Roll back only if current still points to this release and previous "
            "points to the intended recovery release."
        )
    elif all_ok:
        summary = f"Fleet rollout {release_id} succeeded on {len(hosts)} host(s)"
    else:
        summary = f"Fleet rollout {release_id} failed on one or more host(s)"
    return FleetRolloutResult(
        ref,
        sha,
        release_id,
        dry_run=False,
        ok=all_ok,
        hosts=tuple(hosts),
        message=summary,
        controller_timings=timings,
        fleet_split=split == "split",
        rolled_back_after_split=split == "recovered",
    )


def _outcome(run: _HostRun, release_id: str) -> str:
    if _committed(run, release_id):
        return "ok"
    if run.decided is None:
        return "unreachable or unconfirmed"
    raw = run.decided.get("status")
    if raw in {"rolled_back", "rolled_back_manual"}:
        return "rolled back"
    if raw == "active":
        return "active on unconfirmed release"
    return str(run.decided.get("phase") or raw or "failed")


def _recovery_commands(run: _HostRun) -> tuple[str, str]:
    doc = run.decided or run.live or {}
    current = doc.get("current_target")
    path = Path(current) if isinstance(current, str) else None
    home = (
        shlex.quote(str(path.parent.parent))
        if path is not None and path.is_absolute() and path.parent.name == "releases"
        else '"$HOME/.meiva/host"'
    )
    cli = f"cd {home}/current && ./.venv/bin/python -m scripts.host_ops.host_deploy"
    return (f"{cli} status --home {home}", f"{cli} host rollback --home {home}")


def _host_result(run: _HostRun, *, release_id: str, split: SplitOutcome) -> HostRolloutResult:
    doc = run.decided or {}
    stages = [*run.rec.stages(), *_target_stages(run.prepared), *_target_stages(doc)]
    outcome = _outcome(run, release_id)
    committed = outcome == "ok"
    if split == "split" and committed:
        outcome = "active on target"
    message = str(doc.get("message") or run.error or outcome)
    if split is not None:
        message = _split_message(run, outcome, message)
    if run.prune_error is not None:
        message += f" (cleanup was not confirmed: {run.prune_error})"
    return HostRolloutResult(
        run.target.name,
        ok=committed,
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
        recovery_commands=_recovery_commands(run)
        if split == "split" and not _restored(run)
        else (),
    )


def _split_message(run: _HostRun, outcome: str, message: str) -> str:
    doc = run.decided or {}
    message = f"{outcome}: {message}"
    if target := doc.get("current_target"):
        message += f" (current: {target})"
    if outcome == "rolled back" and not _restored(run):
        message += " (previous release or Web acceptance unconfirmed)"
    if run.error is not None and doc:
        message += f" ({run.error})"
    return message
