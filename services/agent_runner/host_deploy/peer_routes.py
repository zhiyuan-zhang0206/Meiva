from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from pydantic import ValidationError

from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.daemon.http_transport import FileBody, RouteAnswer, ServedRoute
from base.native_process.loaded_commit import read_release_record
from base.native_process.os_platform import LockTimeoutError, file_lock

from .config import LocalDeployConfig
from .contracts import (
    DEPLOY_DECISIONS,
    ActivateSpec,
    DeployDecision,
    DeployResult,
    DiskFreeLookup,
    HostLayout,
    SubprocessRunner,
    deploy_decision_path,
    fleet_commit_ready,
    rollback_run_id,
)
from .deploy_prune import run_post_active_prune
from .deploy_timings import StageRecorder, monotonic_from_clock
from .fs_ops import (
    default_disk_free_bytes,
    default_run_subprocess,
    read_deploy_status,
    read_symlink_target,
    write_bytes_atomic,
    write_deploy_status,
)
from .launchd import bootstrap_launchd_agent
from .node_deploy import read_configured_token_file
from .plist import deploy_plist_label, render_deploy_plist
from .staging import copy_local_bundle, prepare_peer_release, stream_bundle_to_disk
from .updater import write_activate_spec
from .wire import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_BUNDLE_PATH,
    DEPLOY_DECIDE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    DeployAction,
    DeployActionRequest,
    DeployPrepareRequest,
    DeployWireError,
    ReleaseAnnouncement,
    ReplayCache,
    SignedDeployAction,
    json_error,
    sign_deploy_action,
    verify_deploy_action,
    verify_release_announcement,
)

_JSON = "application/json"
MAX_DEPLOY_CONTROL_BYTES = 64 * 1024
_ACTIVE_STATUSES = frozenset({"scheduled", "activating"})


def _json_ok(payload: dict[str, object]) -> tuple[int, bytes, str]:
    return 200, json.dumps(payload, separators=(",", ":")).encode("utf-8"), _JSON


@dataclass(slots=True)
class PeerDeployService:
    host_home: Path
    config_path: Path
    user_home: Path
    local_node: str
    port: int
    uid: int
    darwin: bool
    deploy_config: LocalDeployConfig | None
    read_trust: Callable[[], ClusterTrust]
    clock: Callable[[], datetime]
    mint_nonce: Callable[[], str]
    endpoints: dict[str, httpx.URL] = field(default_factory=dict)
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]] | None = None
    http_client: httpx.AsyncClient | None = None
    sign: Callable[[bytes], bytes] | None = None
    bearer_token: str | None = None
    run_subprocess: SubprocessRunner = default_run_subprocess
    disk_free_bytes: DiskFreeLookup = default_disk_free_bytes
    launch_agents_dir: Path | None = None
    xpc_service_name: str | None = None
    fallback_python: Path | None = None
    fallback_source_root: Path = field(default_factory=lambda: Path(__file__).resolve().parents[3])
    replay_cache: ReplayCache = field(init=False)

    def __post_init__(self) -> None:
        layout = HostLayout(self.host_home.resolve())
        self.replay_cache = ReplayCache(persist_path=layout.state_dir / "deploy-nonces.json")

    def _require_deploy_config(self) -> LocalDeployConfig:
        if self.deploy_config is None:
            raise DeployWireError("local peer deploy is not configured", status=403)
        return self.deploy_config

    def _agents_dir(self) -> Path:
        if self.launch_agents_dir is not None:
            return self.launch_agents_dir.resolve()
        return self.user_home.resolve() / "Library" / "LaunchAgents"

    async def handle_bundle(self, raw: bytes) -> RouteAnswer:
        try:
            signed = SignedDeployAction.model_validate_json(raw)
        except ValidationError:
            return 400, json_error("invalid deploy-bundle request"), _JSON
        try:
            trust = await asyncio.to_thread(self.read_trust)
            req = verify_deploy_action(
                signed,
                expected_action="bundle",
                local_node=self.local_node,
                trust=trust,
                allowed_nodes=None,
                clock=self.clock,
                replay_cache=self.replay_cache,
            )
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        layout = HostLayout(self.host_home.resolve())
        bundle_path = layout.deploy_artifacts_dir / req.release_id / f"{req.bundle_kind}.bundle"
        if not bundle_path.is_file():
            return 404, json_error(f"bundle artifact not found for {req.release_id}"), _JSON
        handle = bundle_path.open("rb")
        length = bundle_path.stat().st_size
        return 200, FileBody(handle=handle, length=length), "application/octet-stream"

    async def _fetch_from_peer(
        self,
        announcement: ReleaseAnnouncement,
        bundle_kind: Literal["full", "delta"],
        dest_tar: Path,
    ) -> None:
        expected_sha, expected_bytes = (
            (announcement.delta_bundle_sha256, announcement.delta_bundle_bytes)
            if bundle_kind == "delta"
            else (announcement.bundle_sha256, announcement.bundle_bytes)
        )
        if expected_sha is None:
            raise ValueError(f"Announcement missing sha256 for {bundle_kind} bundle")
        source_host, this_host = announcement.source_node, self.local_node
        if source_host == this_host:
            layout = HostLayout(self.host_home.resolve())
            source = layout.deploy_artifacts_dir / announcement.release_id / f"{bundle_kind}.bundle"
            await asyncio.to_thread(
                copy_local_bundle,
                source,
                dest_tar,
                expected_sha256=expected_sha,
                expected_bytes=expected_bytes,
            )
            return
        if self.http_client is None or self.sign is None:
            raise RuntimeError("peer http client and signer are required to fetch bundles")
        endpoint = self.endpoints.get(source_host)
        if endpoint is None:
            raise ConnectionError(f"source node {source_host!r} has no configured peer endpoint")
        resolved = (
            endpoint if self.resolve_endpoint is None else await self.resolve_endpoint(endpoint)
        )
        url = resolved.copy_with(path=DEPLOY_BUNDLE_PATH, query=None, fragment=None)
        req = DeployActionRequest(
            cluster=announcement.cluster,
            target_node=source_host,
            action="bundle",
            release_id=announcement.release_id,
            bundle_kind=bundle_kind,
            source_node=this_host,
            issued_at_ms=int(self.clock().timestamp() * 1000),
            nonce=self.mint_nonce(),
        )
        signed = sign_deploy_action(req, self.sign, signer_kind="node", signer_node=this_host)
        await stream_bundle_to_disk(
            self.http_client,
            url,
            signed,
            dest_tar,
            expected_sha256=expected_sha,
            expected_bytes=expected_bytes,
            bearer_token=self.bearer_token,
            peer_host=this_host,
        )

    async def handle_prepare(self, raw: bytes) -> RouteAnswer:
        try:
            cfg = self._require_deploy_config()
            payload = DeployPrepareRequest.model_validate_json(raw)
            trust = await asyncio.to_thread(self.read_trust)
            announcement = verify_release_announcement(
                payload.signed_announcement,
                trust=trust,
                controller_nodes=cfg.controller_nodes,
                clock=self.clock,
                replay_cache=self.replay_cache,
            )
        except ValidationError:
            return 400, json_error("invalid deploy-prepare request"), _JSON
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        layout = HostLayout(self.host_home.resolve())
        existing_status = read_deploy_status(
            layout.deploy_runs_dir / f"{announcement.release_id}.json"
        )
        if existing_status is not None and existing_status.get("status") in _ACTIVE_STATUSES:
            return (
                409,
                json_error(f"release {announcement.release_id} activation is in progress"),
                _JSON,
            )

        try:
            res = await prepare_peer_release(
                layout=layout,
                config_path=self.config_path,
                user_home=self.user_home,
                deploy_cfg=cfg,
                announcement=announcement,
                fetch_bundle=lambda kind, dest: self._fetch_from_peer(announcement, kind, dest),
                clock=self.clock,
                run_subprocess=self.run_subprocess,
                disk_free_bytes=self.disk_free_bytes,
                force_rebuild=payload.force_rebuild,
            )
        except Exception as exc:
            cur = read_symlink_target(layout.current_link)
            prev = read_symlink_target(layout.previous_link)
            failed = DeployResult(
                release_id=announcement.release_id,
                status="failed",
                current_target=str(cur) if cur else None,
                previous_target=str(prev) if prev else None,
                backup_dir=None,
                message=str(exc),
            )
            write_deploy_status(
                layout.deploy_runs_dir / f"{announcement.release_id}.json",
                failed,
                now=self.clock(),
                extra={
                    "commit_sha": announcement.commit_sha,
                    "ok": False,
                },
            )
            return 500, json_error(str(exc), extra={"release_id": announcement.release_id}), _JSON
        staged_doc = read_deploy_status(layout.deploy_runs_dir / f"{announcement.release_id}.json")
        return _json_ok(
            {
                "release_id": res.release_id,
                "status": res.status,
                "commit_sha": announcement.commit_sha,
                "message": res.message,
                **_timing_summary(staged_doc),
            }
        )

    def _has_active_deployment(self, layout: HostLayout) -> str | None:
        if not layout.deploy_runs_dir.is_dir():
            return None
        for path in sorted(layout.deploy_runs_dir.glob("*.json")):
            doc = read_deploy_status(path)
            if doc is not None and doc.get("status") in _ACTIVE_STATUSES:
                rid = doc.get("release_id")
                return rid if isinstance(rid, str) else path.stem
        return None

    def _resolve_updater_runtime(
        self, layout: HostLayout, release_id: str
    ) -> tuple[Path, Path, str | None]:
        release_dir = layout.releases_dir / release_id
        venv_python = release_dir / ".venv" / "bin" / "python"
        if not (release_dir / "services").is_dir() or not venv_python.exists():
            raise DeployWireError(f"staged release not found: {release_id}", status=409)
        record = read_release_record(release_dir)
        return venv_python, release_dir, None if record is None else record.commit

    async def _verify_controller_action(
        self,
        signed: SignedDeployAction,
        cfg: LocalDeployConfig,
        action: DeployAction,
    ) -> DeployActionRequest:
        """Verify a deploy action that only a configured controller may send to this host."""
        trust = await asyncio.to_thread(self.read_trust)
        return verify_deploy_action(
            signed,
            expected_action=action,
            local_node=self.local_node,
            trust=trust,
            allowed_nodes=cfg.controller_nodes,
            clock=self.clock,
            replay_cache=self.replay_cache,
        )

    async def handle_activate(self, raw: bytes) -> RouteAnswer:
        try:
            cfg = self._require_deploy_config()
            signed = SignedDeployAction.model_validate_json(raw)
            req = await self._verify_controller_action(signed, cfg, "activate")
        except ValidationError:
            return 400, json_error("invalid deploy-activate request"), _JSON
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        return self._schedule_activation(cfg, req)

    def _schedule_activation(
        self, cfg: LocalDeployConfig, req: DeployActionRequest, *, previous: str | None = None
    ) -> RouteAnswer:
        layout = HostLayout(self.host_home.resolve())
        if active_id := self._has_active_deployment(layout):
            return 409, json_error(f"deployment {active_id} is already in progress"), _JSON

        try:
            updater_python, updater_source, record_sha = self._resolve_updater_runtime(
                layout, req.release_id
            )
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        status_doc = read_deploy_status(layout.deploy_runs_dir / f"{req.release_id}.json")
        release_id = req.release_id
        if previous is not None:
            record = read_release_record(layout.releases_dir / previous)
            if record is None:
                return 409, json_error(f"previous release record not found: {previous}"), _JSON
            release_id, commit_sha = previous, record.commit
        else:
            reported_sha = (status_doc or {}).get("commit_sha")
            commit_sha = record_sha or (
                reported_sha if isinstance(reported_sha, str) else release_id
            )

        run_id = req.release_id if previous is None else rollback_run_id(req.release_id)
        deploy_label = deploy_plist_label(self.local_node, run_id)
        plist_path = self._agents_dir() / f"{deploy_label}.plist"
        spec_path = layout.deploy_runs_dir / f"{run_id}.spec.json"
        status_path = layout.deploy_runs_dir / f"{run_id}.json"

        spec = ActivateSpec(
            release_id=release_id,
            commit_sha=commit_sha,
            host_home=str(layout.host_home),
            config_path=str(self.config_path.resolve()),
            user_home=str(self.user_home.resolve()),
            node_name=self.local_node,
            launch_agents_dir=str(self._agents_dir()),
            local_token_file=read_configured_token_file(self.config_path),
            uid=self.uid,
            port=self.port,
            browser_port=cfg.browser_port,
            web_port=cfg.web_port,
            host_label=cfg.host_label,
            web_label=cfg.web_label,
            deploy_label=deploy_label,
            plist_path=str(plist_path),
            drain_timeout_s=req.drain_timeout_s,
            health_timeout_s=req.health_timeout_s,
            web_health_timeout_s=req.web_health_timeout_s,
            keep_releases=cfg.keep_releases,
            backup_host_db=cfg.backup_host_db,
            force=req.force,
            darwin=self.darwin,
            commit_timeout_s=req.commit_timeout_s,
            rollback_from=req.release_id if previous is not None else None,
        )
        if previous is None:
            deploy_decision_path(layout, req.release_id).unlink(missing_ok=True)
        write_activate_spec(spec_path, spec)
        plist_bytes = render_deploy_plist(
            host_home=layout.host_home,
            user_home=self.user_home,
            python_bin=updater_python,
            source_root=updater_source,
            spec_path=spec_path,
            release_id=run_id,
            label=deploy_label,
            extra_path=cfg.extra_path,
        )
        write_bytes_atomic(plist_path, plist_bytes, mode=0o600)

        scheduled = DeployResult(
            release_id=run_id,
            status="scheduled",
            current_target=str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
            previous_target=str(prev)
            if (prev := read_symlink_target(layout.previous_link))
            else None,
            backup_dir=None,
            message=f"Scheduled transient launchd updater {deploy_label}",
        )
        write_deploy_status(
            status_path,
            scheduled,
            now=self.clock(),
            extra={
                "commit_sha": commit_sha,
                "deploy_label": deploy_label,
            },
        )
        try:
            bootstrap_launchd_agent(
                uid=self.uid,
                label=deploy_label,
                plist_path=plist_path,
                run_subprocess=self.run_subprocess,
                xpc_service_name=self.xpc_service_name,
            )
        except Exception as exc:
            plist_path.unlink(missing_ok=True)
            spec_path.unlink(missing_ok=True)
            failed = DeployResult(
                release_id=run_id,
                status="failed",
                current_target=scheduled.current_target,
                previous_target=scheduled.previous_target,
                backup_dir=None,
                message=f"Failed to bootstrap launchd updater: {exc}",
            )
            write_deploy_status(
                status_path,
                failed,
                now=self.clock(),
                extra={"commit_sha": commit_sha, "ok": False},
            )
            return 500, json_error(failed.message), _JSON

        return _json_ok(
            {
                "release_id": run_id,
                "status": "scheduled",
                "deploy_label": deploy_label,
                "plist_path": str(plist_path),
                "message": scheduled.message,
            }
        )

    async def handle_status(self, raw: bytes) -> RouteAnswer:
        try:
            cfg = self._require_deploy_config()
            signed = SignedDeployAction.model_validate_json(raw)
            req = await self._verify_controller_action(signed, cfg, "status")
        except ValidationError:
            return 400, json_error("invalid deploy-status request"), _JSON
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        layout = HostLayout(self.host_home.resolve())
        doc = read_deploy_status(layout.deploy_runs_dir / f"{req.release_id}.json")
        if doc is None:
            return 404, json_error(f"deploy status not found for {req.release_id}"), _JSON
        current = read_symlink_target(layout.current_link)
        previous = read_symlink_target(layout.previous_link)
        return _json_ok(
            {
                **doc,
                "current_target": str(current) if current else None,
                "previous_target": str(previous) if previous else None,
            }
        )

    async def handle_decide(self, raw: bytes) -> RouteAnswer:
        """Accept the controller's commit, rollback, or prune command."""
        try:
            cfg = self._require_deploy_config()
            signed = SignedDeployAction.model_validate_json(raw)
            action = _control_action(signed)
            req = await self._verify_controller_action(signed, cfg, action)
        except ValidationError:
            return 400, json_error("invalid deploy-decide request"), _JSON
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        layout = HostLayout(self.host_home.resolve())
        if action == "prune":
            return await asyncio.to_thread(
                self._prune_active, layout, req.release_id, cfg.keep_releases
            )
        doc = read_deploy_status(layout.deploy_runs_dir / f"{req.release_id}.json")
        if doc is None:
            return 404, json_error(f"deploy status not found for {req.release_id}"), _JSON
        if action == "rollback_committed":
            return self._rollback_committed(layout, cfg, req, doc)
        if action == "commit" and (
            not fleet_commit_ready(doc)
            or read_symlink_target(layout.current_link) != layout.releases_dir / req.release_id
        ):
            return (
                409,
                json_error(f"{req.release_id} is no longer healthy and awaiting commit"),
                _JSON,
            )
        if action == "rollback" and doc.get("status") not in _ACTIVE_STATUSES:
            return _json_ok(doc)
        write_bytes_atomic(
            deploy_decision_path(layout, req.release_id), action.encode("ascii"), mode=0o600
        )
        return _json_ok(doc)

    def _rollback_committed(
        self,
        layout: HostLayout,
        cfg: LocalDeployConfig,
        req: DeployActionRequest,
        doc: dict[str, object],
    ) -> RouteAnswer:
        previous = read_symlink_target(layout.previous_link)
        current = layout.releases_dir / req.release_id
        if (
            doc.get("status") != "active"
            or doc.get("ok") is not True
            or read_symlink_target(layout.current_link) != current
            or previous is None
            or previous.parent != layout.releases_dir
            or previous == current
            or doc.get("previous_target") != str(previous)
        ):
            return 409, json_error(f"cannot restore previous release from {req.release_id}"), _JSON
        # Run the same updater from current, as with a manual host rollback.
        return self._schedule_activation(cfg, req, previous=previous.name)

    def _prune_active(self, layout: HostLayout, release_id: str, keep_releases: int) -> RouteAnswer:
        status_path = layout.deploy_runs_dir / f"{release_id}.json"
        try:
            with file_lock(layout.activation_lock, timeout_s=5.0):
                doc = read_deploy_status(status_path)
                if (
                    doc is None
                    or doc.get("status") != "active"
                    or doc.get("ok") is not True
                    or read_symlink_target(layout.current_link) != layout.releases_dir / release_id
                ):
                    return (
                        409,
                        json_error(f"{release_id} is not the committed current release"),
                        _JSON,
                    )
                recorder = StageRecorder(
                    release_id=release_id,
                    leg="activate",
                    clock=self.clock,
                    monotonic=monotonic_from_clock(self.clock),
                    status_path=status_path,
                )
                ok = run_post_active_prune(
                    release_id,
                    keep_releases,
                    layout,
                    recorder=recorder,
                    status_path=status_path,
                )
        except LockTimeoutError as exc:
            return 409, json_error(str(exc)), _JSON
        if not ok:
            return 500, json_error(f"prune failed for {release_id}; see its deploy status"), _JSON
        return _json_ok({"release_id": release_id, "status": "pruned"})


def _control_action(
    signed: SignedDeployAction,
) -> DeployDecision | Literal["prune", "rollback_committed"]:
    action = signed.request.action
    if action in ("prune", "rollback_committed"):
        return action
    for decision in DEPLOY_DECISIONS:
        if action == decision:
            return decision
    raise DeployWireError("invalid deploy control action", status=400)


def _timing_summary(doc: dict[str, object] | None) -> dict[str, object]:
    """Stage breakdown keys of a status document, empty when none were recorded."""
    if doc is None:
        return {}
    return {
        key: doc[key] for key in ("stages", "timings", "cache_hits", "bundle_kind") if key in doc
    }


def build_deploy_route_table(
    service: PeerDeployService,
) -> tuple[tuple[str, ServedRoute, int], ...]:
    return (
        (DEPLOY_BUNDLE_PATH, service.handle_bundle, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_PREPARE_PATH, service.handle_prepare, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_ACTIVATE_PATH, service.handle_activate, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_STATUS_PATH, service.handle_status, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_DECIDE_PATH, service.handle_decide, MAX_DEPLOY_CONTROL_BYTES),
    )


def build_deploy_routes(
    service: PeerDeployService,
) -> dict[tuple[Literal["POST"], str], ServedRoute]:
    return {("POST", path): handler for path, handler, _limit in build_deploy_route_table(service)}
