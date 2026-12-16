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

from .config import LocalDeployConfig
from .contracts import (
    ActivateSpec,
    DeployResult,
    DiskFreeLookup,
    HostLayout,
    SubprocessRunner,
)
from .fs_ops import (
    default_disk_free_bytes,
    default_run_subprocess,
    read_deploy_status,
    read_symlink_target,
    write_bytes_atomic,
    write_deploy_status,
)
from .launchd import bootstrap_launchd_agent
from .plist import deploy_plist_label, render_deploy_plist
from .staging import prepare_peer_release, stream_bundle_to_disk
from .updater import write_activate_spec
from .wire import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_BUNDLE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    ComponentName,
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

        if req.component is None:
            return 400, json_error("deploy-bundle requires component"), _JSON
        layout = HostLayout(self.host_home.resolve())
        bundle_path = layout.deploy_artifacts_dir / req.release_id / f"{req.component}.tar.gz"
        if not bundle_path.is_file():
            return 404, json_error(f"bundle artifact not found for {req.release_id}"), _JSON
        handle = bundle_path.open("rb")
        length = bundle_path.stat().st_size
        return 200, FileBody(handle=handle, length=length), "application/gzip"

    async def _fetch_from_peer(
        self,
        announcement: ReleaseAnnouncement,
        component: ComponentName,
        dest_tar: Path,
    ) -> None:
        if self.http_client is None or self.sign is None:
            raise RuntimeError("peer http client and signer are required to fetch bundles")
        endpoint = self.endpoints.get(announcement.source_node)
        if endpoint is None:
            raise ConnectionError(
                f"source node {announcement.source_node!r} has no configured peer endpoint"
            )
        resolved = (
            endpoint if self.resolve_endpoint is None else await self.resolve_endpoint(endpoint)
        )
        url = resolved.copy_with(path=DEPLOY_BUNDLE_PATH, query=None, fragment=None)
        req = DeployActionRequest(
            cluster=announcement.cluster,
            target_node=announcement.source_node,
            action="bundle",
            release_id=announcement.release_id,
            component=component,
            source_node=self.local_node,
            issued_at_ms=int(self.clock().timestamp() * 1000),
            nonce=self.mint_nonce(),
        )
        signed = sign_deploy_action(req, self.sign, signer_kind="node", signer_node=self.local_node)
        expected_sha = (
            announcement.backend_tar_sha256
            if component == "backend"
            else announcement.web_tar_sha256
        )
        expected_bytes = (
            announcement.backend_tar_bytes if component == "backend" else announcement.web_tar_bytes
        )
        if expected_sha is None:
            raise ValueError(f"Announcement missing sha256 for {component}")
        await stream_bundle_to_disk(
            self.http_client,
            url,
            signed,
            dest_tar,
            expected_sha256=expected_sha,
            expected_bytes=expected_bytes,
            bearer_token=self.bearer_token,
            peer_host=self.local_node,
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
                fetch_bundle=lambda comp, dest: self._fetch_from_peer(announcement, comp, dest),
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
                    "components": list(announcement.components),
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
                "components": list(announcement.components),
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
        self,
        layout: HostLayout,
        release_id: str,
        components: tuple[ComponentName, ...],
        *,
        default_python: Path,
    ) -> tuple[Path, Path, str | None]:
        if "backend" in components:
            release_dir = layout.releases_dir / release_id
            source_dir = release_dir / "source"
            venv_python = release_dir / ".venv" / "bin" / "python"
            if not source_dir.is_dir() or not venv_python.exists():
                raise DeployWireError(f"staged backend release not found: {release_id}", status=409)
            record = read_release_record(source_dir)
            return venv_python, source_dir, None if record is None else record.commit
        current = read_symlink_target(layout.current_link)
        if current is not None:
            cur_py = current / ".venv" / "bin" / "python"
            cur_src = current / "source"
            if cur_py.exists() and cur_src.is_dir():
                return cur_py, cur_src, None
        return self.fallback_python or default_python, self.fallback_source_root, None

    async def handle_activate(self, raw: bytes) -> RouteAnswer:
        try:
            cfg = self._require_deploy_config()
            signed = SignedDeployAction.model_validate_json(raw)
            trust = await asyncio.to_thread(self.read_trust)
            req = verify_deploy_action(
                signed,
                expected_action="activate",
                local_node=self.local_node,
                trust=trust,
                allowed_nodes=cfg.controller_nodes,
                clock=self.clock,
                replay_cache=self.replay_cache,
            )
        except ValidationError:
            return 400, json_error("invalid deploy-activate request"), _JSON
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        layout = HostLayout(self.host_home.resolve())
        if active_id := self._has_active_deployment(layout):
            return 409, json_error(f"deployment {active_id} is already in progress"), _JSON

        web_unchanged, web_error = _check_staged_web(layout, req)
        if web_error is not None:
            return web_error

        try:
            updater_python, updater_source, record_sha = self._resolve_updater_runtime(
                layout, req.release_id, req.components, default_python=cfg.python_bin
            )
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        status_doc = read_deploy_status(layout.deploy_runs_dir / f"{req.release_id}.json")
        commit_sha = record_sha or (
            str(status_doc.get("commit_sha"))
            if status_doc is not None and isinstance(status_doc.get("commit_sha"), str)
            else req.release_id
        )

        deploy_label = deploy_plist_label(self.local_node, req.release_id)
        plist_path = self._agents_dir() / f"{deploy_label}.plist"
        spec_path = layout.deploy_runs_dir / f"{req.release_id}.spec.json"

        spec = ActivateSpec(
            release_id=req.release_id,
            commit_sha=commit_sha,
            components=req.components,
            host_home=str(layout.host_home),
            config_path=str(self.config_path.resolve()),
            user_home=str(self.user_home.resolve()),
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
            web_unchanged=web_unchanged,
        )
        write_activate_spec(spec_path, spec)
        plist_bytes = render_deploy_plist(
            host_home=layout.host_home,
            user_home=self.user_home,
            python_bin=updater_python,
            source_root=updater_source,
            spec_path=spec_path,
            release_id=req.release_id,
            label=deploy_label,
            extra_path=cfg.extra_path,
        )
        write_bytes_atomic(plist_path, plist_bytes, mode=0o644)

        scheduled = DeployResult(
            release_id=req.release_id,
            status="scheduled",
            current_target=str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
            previous_target=str(prev)
            if (prev := read_symlink_target(layout.previous_link))
            else None,
            backup_dir=None,
            message=f"Scheduled transient launchd updater {deploy_label}",
        )
        write_deploy_status(
            layout.deploy_runs_dir / f"{req.release_id}.json",
            scheduled,
            now=self.clock(),
            extra={
                "commit_sha": commit_sha,
                "components": list(req.components),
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
                release_id=req.release_id,
                status="failed",
                current_target=scheduled.current_target,
                previous_target=scheduled.previous_target,
                backup_dir=None,
                message=f"Failed to bootstrap launchd updater: {exc}",
            )
            write_deploy_status(
                layout.deploy_runs_dir / f"{req.release_id}.json",
                failed,
                now=self.clock(),
                extra={"commit_sha": commit_sha, "components": list(req.components), "ok": False},
            )
            return 500, json_error(failed.message), _JSON

        return _json_ok(
            {
                "release_id": req.release_id,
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
            trust = await asyncio.to_thread(self.read_trust)
            req = verify_deploy_action(
                signed,
                expected_action="status",
                local_node=self.local_node,
                trust=trust,
                allowed_nodes=cfg.controller_nodes,
                clock=self.clock,
                replay_cache=self.replay_cache,
            )
        except ValidationError:
            return 400, json_error("invalid deploy-status request"), _JSON
        except DeployWireError as exc:
            return exc.status, json_error(str(exc)), _JSON

        layout = HostLayout(self.host_home.resolve())
        doc = read_deploy_status(layout.deploy_runs_dir / f"{req.release_id}.json")
        if doc is None:
            return 404, json_error(f"deploy status not found for {req.release_id}"), _JSON
        return _json_ok(doc)


def _check_staged_web(
    layout: HostLayout, req: DeployActionRequest
) -> tuple[bool, RouteAnswer | None]:
    """Whether prepare found the active web build reusable, or a 409 when web is not staged."""
    if "web" not in req.components:
        return False, None
    prepared = read_deploy_status(layout.deploy_runs_dir / f"{req.release_id}.json")
    if prepared is not None and prepared.get("web_unchanged") is True:
        return True, None
    if not (layout.web_releases_dir / req.release_id / ".next" / "BUILD_ID").is_file():
        return False, (409, json_error(f"staged web release not found: {req.release_id}"), _JSON)
    return False, None


def _timing_summary(doc: dict[str, object] | None) -> dict[str, object]:
    """Stage breakdown keys of a status document, empty when none were recorded."""
    if doc is None:
        return {}
    return {
        key: doc[key] for key in ("stages", "timings", "cache_hits", "web_unchanged") if key in doc
    }


def build_deploy_route_table(
    service: PeerDeployService,
) -> tuple[tuple[str, ServedRoute, int], ...]:
    return (
        (DEPLOY_BUNDLE_PATH, service.handle_bundle, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_PREPARE_PATH, service.handle_prepare, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_ACTIVATE_PATH, service.handle_activate, MAX_DEPLOY_CONTROL_BYTES),
        (DEPLOY_STATUS_PATH, service.handle_status, MAX_DEPLOY_CONTROL_BYTES),
    )


def build_deploy_routes(
    service: PeerDeployService,
) -> dict[tuple[Literal["POST"], str], ServedRoute]:
    return {("POST", path): handler for path, handler, _limit in build_deploy_route_table(service)}
