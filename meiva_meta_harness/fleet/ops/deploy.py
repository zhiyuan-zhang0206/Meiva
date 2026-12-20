"""Peer fleet update to one unified release.

Prepare every selected host, then activate every host. A host whose update fails stays where it
stopped: the controller reports each host's state and never sends a restore command.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import DeployOperation, ProcessKind, deploy_timeout_s
from base.native_process.code_version import first_parent_count
from base.native_process.loaded_commit import ReleaseRecord
from meiva_meta_harness.fleet.ops.config import (
    FleetConfig as FleetConfig,
)
from meiva_meta_harness.fleet.ops.config import (
    FleetHostTarget as FleetHostTarget,
)
from meiva_meta_harness.fleet.ops.config import (
    FleetRolloutResult as FleetRolloutResult,
)
from meiva_meta_harness.fleet.ops.config import (
    HostRolloutResult as HostRolloutResult,
)
from meiva_meta_harness.fleet.ops.config import (
    Runner as Runner,
)
from meiva_meta_harness.fleet.ops.config import (
    default_runner as default_runner,
)
from meiva_meta_harness.fleet.ops.config import (
    load_fleet_config as load_fleet_config,
)
from meiva_meta_harness.fleet.ops.config import (
    load_peer_controller as load_peer_controller,
)
from meiva_meta_harness.fleet.ops.peer_client import (
    PeerControllerConfig,
    activate_and_wait_via_peer,
    build_release_announcement,
    peer_endpoint,
    prepare_target_via_peer,
    stage_release_artifacts,
    status_via_peer,
)
from meiva_meta_harness.host.git.gitenv import git_env
from meiva_meta_harness.host_deploy import (
    DeployPrepareReply,
    DeployStatusReply,
    Monotonic,
    ReleaseAnnouncement,
    Sleep,
)
from meiva_meta_harness.host_deploy.fs_ops import default_run_subprocess, read_symlink_target
from meiva_meta_harness.host_deploy.git_store import StagedBundles

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

BundleStager = Callable[[PeerControllerConfig, Path, str, str, str | None], StagedBundles]
PrepareFn = Callable[..., DeployPrepareReply]
ActivateFn = Callable[..., DeployStatusReply]
StatusFn = Callable[..., DeployStatusReply]


def _run_release_git(repo: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    kind = ProcessKind.DEPLOY_CHILD
    return run_bounded(
        kind,
        argv,
        deploy_timeout_s(DeployOperation.GIT),
        cwd=repo,
        env=git_env(child_environment(kind)),
        capture_output=True,
        text=True,
    )


def default_bundle_stager(
    controller: PeerControllerConfig,
    repo_path: Path,
    release_id: str,
    sha: str,
    base_release_id: str | None,
) -> StagedBundles:
    """Store the release commit in the controller's `deploy.git` and write its bundles."""
    done = default_run_subprocess(
        ["git", "-C", str(repo_path), "show", "-s", "--format=%cI", sha],
        None,
        operation=DeployOperation.GIT,
    )
    committed = (
        datetime.fromisoformat(done[1].strip()).astimezone(UTC).isoformat()
        if done[0] == 0 and done[1].strip()
        else datetime.now(UTC).isoformat()
    )
    record = ReleaseRecord(
        commit=sha,
        code_version=first_parent_count(repo_path, sha, run_git=_run_release_git),
        committed_at=committed,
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


def _resolve_controller(
    config: FleetConfig, controller: PeerControllerConfig | None, controller_home: Path | None
) -> PeerControllerConfig:
    if controller is not None:
        return controller
    if controller_home is None:
        if config.controller_home is None:
            raise ValueError("A fleet update needs --controller-home or controller_home")
        controller_home = Path(config.controller_home)
    return load_peer_controller(controller_home)


def _plan_host(
    target: FleetHostTarget, *, release_id: str, peer_url: str | None
) -> HostRolloutResult:
    via = f" via peer ({peer_url})" if peer_url is not None else ""
    return HostRolloutResult(
        target.name,
        ok=True,
        message=f"Would deploy {release_id} to {target.name}{via}",
    )


@dataclass
class _HostRun:
    """Per-host state carried across the prepare and activate phases."""

    target: FleetHostTarget
    prepared: DeployPrepareReply | None = None
    final: DeployStatusReply | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _Ctx:
    client: httpx.Client
    controller: PeerControllerConfig
    release_id: str
    announcement: ReleaseAnnouncement
    monotonic: Monotonic
    sleep: Sleep
    force_rebuild: bool
    prepare_fn: PrepareFn
    activate_fn: ActivateFn
    status_fn: StatusFn


def _prepare(run: _HostRun, ctx: _Ctx) -> None:
    try:
        run.prepared = ctx.prepare_fn(
            client=ctx.client,
            controller=ctx.controller,
            target_node=run.target.name,
            announcement=ctx.announcement,
            force_rebuild=ctx.force_rebuild,
        )
    except Exception as exc:
        run.error = str(exc)


def _activate(run: _HostRun, ctx: _Ctx) -> None:
    try:
        run.final = ctx.activate_fn(
            client=ctx.client,
            controller=ctx.controller,
            target_node=run.target.name,
            release_id=ctx.release_id,
            drain_timeout_s=run.target.drain_timeout_s,
            health_timeout_s=run.target.health_timeout_s,
            web_health_timeout_s=run.target.web_health_timeout_s,
            force=run.target.force,
            monotonic=ctx.monotonic,
            sleep=ctx.sleep,
        )
    except Exception as exc:
        run.error = str(exc)


def _confirm(run: _HostRun, ctx: _Ctx) -> None:
    """Read the Host's own report once after an unconfirmed activation."""
    try:
        run.final = ctx.status_fn(
            client=ctx.client,
            controller=ctx.controller,
            target_host=run.target.name,
            release_id=ctx.release_id,
        )
    except Exception as exc:
        run.error = f"{run.error}; status confirmation failed: {exc}"


def _points_to(doc: DeployStatusReply, release_id: str) -> bool:
    current = doc.current_target
    return current is not None and Path(current).name == release_id


def _updated(run: _HostRun, release_id: str) -> bool:
    doc = run.final
    return (
        doc is not None
        and doc.status == "active"
        and doc.ok is True
        and _points_to(doc, release_id)
    )


def _each(runs: Sequence[_HostRun], step: Callable[[_HostRun], None]) -> None:
    if not runs:
        return
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        for fut in [pool.submit(step, r) for r in runs]:
            fut.result()


def _two_phase(runs: Sequence[_HostRun], ctx: _Ctx) -> tuple[HostRolloutResult, ...]:
    """Prepare every Host before switching any of them."""
    _each(runs, lambda run: _prepare(run, ctx))
    if any(run.error is not None for run in runs):
        return tuple(
            HostRolloutResult(
                run.target.name,
                ok=False,
                message=(
                    "another host failed prepare"
                    if run.error is None
                    else f"prepare failed: {run.error}"
                ),
                outcome="staged" if run.error is None else "failed",
            )
            for run in runs
        )
    _each(runs, lambda run: _activate(run, ctx))
    _each([run for run in runs if run.final is None], lambda run: _confirm(run, ctx))
    return tuple(_host_result(run, release_id=ctx.release_id) for run in runs)


def deploy_fleet(
    config: FleetConfig,
    *,
    repo_path: Path,
    ref: str = "origin/main",
    target_names: Sequence[str] | None = None,
    dry_run: bool = False,
    controller: PeerControllerConfig | None = None,
    controller_home: Path | None = None,
    runner: Runner = default_runner,
    monotonic: Monotonic = time.monotonic,
    sleep: Sleep = time.sleep,
    peer_client: httpx.Client | None = None,
    force_rebuild: bool = False,
    stage_bundles: BundleStager = default_bundle_stager,
    prepare_fn: PrepareFn = prepare_target_via_peer,
    activate_fn: ActivateFn = activate_and_wait_via_peer,
    status_fn: StatusFn = status_via_peer,
) -> FleetRolloutResult:
    cleaned_ref, selected = _select_targets(config, ref=ref, target_names=target_names)
    controller = _resolve_controller(config, controller, controller_home)
    endpoints = {target.name: peer_endpoint(controller, target.name) for target in selected}
    sha = _resolve_git_sha(repo_path, cleaned_ref, runner)
    release_id = f"rel-{sha[:10]}"
    if dry_run:
        planned = tuple(
            _plan_host(target, release_id=release_id, peer_url=endpoints[target.name])
            for target in selected
        )
        return FleetRolloutResult(
            cleaned_ref,
            sha,
            release_id,
            dry_run=True,
            ok=True,
            hosts=planned,
            message=f"Planned fleet rollout {release_id} for {len(planned)} host(s)",
        )
    current = read_symlink_target(controller.host_home / "current")
    base_release_id = None if current is None else current.name
    bundles = stage_bundles(controller, repo_path, release_id, sha, base_release_id)
    announcement = build_release_announcement(
        controller=controller,
        release_id=release_id,
        commit_sha=sha,
        bundles=bundles,
        base_release_id=base_release_id,
    )
    owns_client = peer_client is None
    client = httpx.Client(trust_env=False) if peer_client is None else peer_client
    ctx = _Ctx(
        client=client,
        controller=controller,
        release_id=release_id,
        announcement=announcement,
        monotonic=monotonic,
        sleep=sleep,
        force_rebuild=force_rebuild,
        prepare_fn=prepare_fn,
        activate_fn=activate_fn,
        status_fn=status_fn,
    )
    try:
        hosts = _two_phase([_HostRun(target) for target in selected], ctx)
    finally:
        if owns_client:
            client.close()
    ok = all(host.ok for host in hosts)
    message = (
        f"Fleet update {release_id} succeeded on {len(hosts)} host(s)"
        if ok
        else _incomplete_summary(hosts, release_id)
    )
    return FleetRolloutResult(
        cleaned_ref, sha, release_id, dry_run=False, ok=ok, hosts=hosts, message=message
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
    return "failed" if run.final.status == "failed" else "unconfirmed"


def _host_message(doc: DeployStatusReply | None, outcome: str, error: str | None) -> str:
    message = outcome if doc is None else doc.message or outcome
    if error is not None:
        message = f"{message} ({error})" if doc is not None and doc.message else error
    return message


def _doc_timing(doc: DeployStatusReply | None) -> tuple[float | None, float | None]:
    if doc is None:
        return None, None
    return doc.host_downtime_external_s, doc.host_downtime_internal_s


def _doc_targets(
    doc: DeployStatusReply | None,
) -> tuple[str | None, str | None, str | None]:
    if doc is None:
        return None, None, None
    return doc.current_target, doc.previous_target, doc.failed_service


def _doc_services(
    doc: DeployStatusReply | None,
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    if doc is None:
        return (), (), False
    return (
        doc.restarted_services or (),
        doc.skipped_services or (),
        doc.quiesced is True,
    )


def _prepared_values(prepared: DeployPrepareReply | None) -> tuple[str | None, tuple[str, ...]]:
    if prepared is None:
        return None, ()
    return prepared.bundle_kind, prepared.cache_hits or ()


def _host_result(run: _HostRun, *, release_id: str) -> HostRolloutResult:
    doc = run.final
    outcome = _outcome(run, release_id)
    restarted, skipped, quiesced = _doc_services(doc)
    external_s, internal_s = _doc_timing(doc)
    current, previous, failed = _doc_targets(doc)
    bundle_kind, cache_hits = _prepared_values(run.prepared)
    return HostRolloutResult(
        run.target.name,
        ok=outcome == "ok",
        message=_host_message(doc, outcome, run.error),
        restarted_services=restarted,
        skipped_services=skipped,
        bundle_kind=bundle_kind,
        cache_hits=cache_hits,
        host_downtime_external_s=external_s,
        host_downtime_internal_s=internal_s,
        outcome=outcome,
        current_target=current,
        previous_target=previous,
        failed_service=failed,
        quiesced=quiesced,
    )
