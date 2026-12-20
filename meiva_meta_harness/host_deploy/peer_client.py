from __future__ import annotations

import json
import logging
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel, ValidationError

from base.native_process.loaded_commit import ReleaseRecord
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError, post_peer_bytes_sync

from .contracts import HostLayout, Monotonic, Sleep, SubprocessRunner
from .deploy_timings import StageRecorder
from .fs_ops import prune_backups
from .git_store import BundleInfo, StagedBundles, stage_controller_git_bundles
from .wire import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    MAX_DEPLOY_REPLY_BYTES,
    DeployAction,
    DeployActionRequest,
    DeployActivateReply,
    DeployPrepareReply,
    DeployPrepareRequest,
    DeployStatusReply,
    ReleaseAnnouncement,
    deploy_status_error,
)

_log = logging.getLogger(__name__)
_TERMINAL_STATUSES = frozenset({"active", "failed"})


def _terminal(reply: DeployStatusReply) -> bool:
    return reply.status in _TERMINAL_STATUSES


@dataclass(frozen=True, slots=True)
class PeerControllerConfig:
    node: str
    host_home: Path
    bearer_token: str | None = None
    endpoints: dict[str, str] | None = None


def stage_release_artifacts(
    *,
    artifacts_root: Path,
    controller_home: Path,
    release_id: str,
    commit_sha: str,
    repo_path: Path,
    release_record: ReleaseRecord,
    base_release_id: str | None,
    run: SubprocessRunner,
    keep_artifacts: int = 3,
    recorder: StageRecorder | None = None,
) -> StagedBundles:
    """Write `full.bundle` (and `delta.bundle` over the base) under `artifacts_root/release_id`."""
    release_dir = artifacts_root / release_id
    with _scope(recorder, "bundle_stage") as scope_meta:
        staged = stage_controller_git_bundles(
            repo_path,
            controller_home,
            release_id=release_id,
            commit_sha=commit_sha,
            release_record=release_record,
            base_release_id=base_release_id,
            out_dir=release_dir,
            run=run,
        )
        _ = staged.full.path.replace(release_dir / "full.bundle")
        full = BundleInfo(release_dir / "full.bundle", staged.full.sha256, staged.full.size_bytes)
        delta = staged.delta
        if delta is not None:
            _ = delta.path.replace(release_dir / "delta.bundle")
            delta = BundleInfo(release_dir / "delta.bundle", delta.sha256, delta.size_bytes)
        scope_meta["full_bytes"] = full.size_bytes
        scope_meta["delta_bytes"] = 0 if delta is None else delta.size_bytes
    _ = prune_backups(artifacts_root, keep=keep_artifacts, protected_names={release_id})
    return StagedBundles(full=full, delta=delta)


def build_release_announcement(
    *,
    controller: PeerControllerConfig,
    release_id: str,
    commit_sha: str,
    bundles: StagedBundles,
    base_release_id: str | None,
) -> ReleaseAnnouncement:
    delta = bundles.delta
    return ReleaseAnnouncement(
        release_id=release_id,
        commit_sha=commit_sha,
        bundle_sha256=bundles.full.sha256,
        bundle_bytes=bundles.full.size_bytes,
        delta_bundle_sha256=None if delta is None else delta.sha256,
        delta_bundle_bytes=0 if delta is None else delta.size_bytes,
        base_release_id=base_release_id if delta is not None else None,
        source_node=controller.node,
    )


def _post_json[T: BaseModel](
    client: httpx.Client,
    url: str,
    payload: bytes,
    *,
    reply: type[T],
    bearer_token: str | None,
    timeout_s: float,
) -> T:
    try:
        raw = post_peer_bytes_sync(
            client,
            url,
            payload,
            limit=MAX_DEPLOY_REPLY_BYTES,
            timeout_s=timeout_s,
            bearer_token=bearer_token,
        )
    except PeerHTTPStatusError as exc:
        raise deploy_status_error(exc.status, exc.body) from exc
    try:
        return reply.model_validate_json(raw)
    except ValidationError as exc:
        raise ValueError(f"invalid peer reply from {url}") from exc


def prepare_target_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_node: str,
    target_peer_url: str,
    announcement: ReleaseAnnouncement,
    prepare_timeout_s: float = 600.0,
    force_rebuild: bool = False,
    recorder: StageRecorder | None = None,
) -> DeployPrepareReply:
    """Ask the target to fetch the release bundle, materialize it and build pooled deps."""
    prepare_doc = DeployPrepareRequest(
        announcement=announcement, wait=True, force_rebuild=force_rebuild
    ).model_dump(mode="json")
    with _scope(recorder, "prepare", target=target_node):
        prepared = _post_json(
            client,
            f"{target_peer_url.rstrip('/')}{DEPLOY_PREPARE_PATH}",
            json.dumps(prepare_doc).encode("utf-8"),
            reply=DeployPrepareReply,
            bearer_token=controller.bearer_token,
            timeout_s=prepare_timeout_s,
        )
    _record_bundle_transfer(recorder, prepared, target_node)
    return prepared


def activate_and_wait_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_node: str,
    target_peer_url: str,
    release_id: str,
    drain_timeout_s: float,
    health_timeout_s: float,
    web_health_timeout_s: float,
    force: bool,
    monotonic: Monotonic,
    sleep: Sleep,
    poll_s: float = 0.5,
    recorder: StageRecorder | None = None,
) -> DeployStatusReply:
    """Trigger activation of a prepared release and poll until its status is terminal."""
    base = target_peer_url.rstrip("/")
    act = _action_request(
        target_node,
        "activate",
        release_id,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
        force=force,
    )
    with _scope(recorder, "activate_trigger", target=target_node):
        _ = _post_json(
            client,
            f"{base}{DEPLOY_ACTIVATE_PATH}",
            act.model_dump_json().encode("utf-8"),
            reply=DeployActivateReply,
            bearer_token=controller.bearer_token,
            timeout_s=30.0,
        )
    with _scope(recorder, "status_poll", target=target_node):
        return _poll_terminal_status(
            client=client,
            controller=controller,
            target_host=target_node,
            base=base,
            release_id=release_id,
            budget_s=drain_timeout_s + health_timeout_s + web_health_timeout_s + 60.0,
            monotonic=monotonic,
            sleep=sleep,
            poll_s=poll_s,
        )


def status_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_host: str,
    target_peer_url: str,
    release_id: str,
) -> DeployStatusReply:
    status = _action_request(target_host, "status", release_id)
    return _post_json(
        client,
        f"{target_peer_url.rstrip('/')}{DEPLOY_STATUS_PATH}",
        status.model_dump_json().encode("utf-8"),
        reply=DeployStatusReply,
        bearer_token=controller.bearer_token,
        timeout_s=5.0,
    )


def deploy_target_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_node: str,
    target_peer_url: str,
    announcement: ReleaseAnnouncement,
    drain_timeout_s: float,
    health_timeout_s: float,
    web_health_timeout_s: float,
    force: bool,
    monotonic: Monotonic,
    sleep: Sleep,
    prepare_timeout_s: float = 600.0,
    poll_s: float = 0.5,
    force_rebuild: bool = False,
    recorder: StageRecorder | None = None,
) -> DeployStatusReply:
    _ = prepare_target_via_peer(
        client=client,
        controller=controller,
        target_node=target_node,
        target_peer_url=target_peer_url,
        announcement=announcement,
        prepare_timeout_s=prepare_timeout_s,
        force_rebuild=force_rebuild,
        recorder=recorder,
    )
    return activate_and_wait_via_peer(
        client=client,
        controller=controller,
        target_node=target_node,
        target_peer_url=target_peer_url,
        release_id=announcement.release_id,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
        force=force,
        monotonic=monotonic,
        sleep=sleep,
        poll_s=poll_s,
        recorder=recorder,
    )


def _scope(
    recorder: StageRecorder | None, name: str, *, target: str | None = None
) -> AbstractContextManager[dict[str, object]]:
    if recorder is None:
        return nullcontext(dict[str, object]())
    return recorder.stage(name) if target is None else recorder.stage(name, target=target)


def _record_bundle_transfer(
    recorder: StageRecorder | None, prepared: DeployPrepareReply, target_node: str
) -> None:
    """Report the target-observed bundle fetch as the controller's upload time for this host."""
    if recorder is None:
        return
    fetched = _bundle_fetch_seconds(prepared)
    if fetched:
        recorder.add(
            "bundle_upload",
            duration_s=max(fetched),
            target=target_node,
            source="target_bundle_fetch",
        )


def _bundle_fetch_seconds(prepared: DeployPrepareReply) -> list[float]:
    return [stage.duration_s for stage in prepared.stages or () if stage.name == "bundle_fetch"]


def _action_request(
    target_host: str,
    action: DeployAction,
    release_id: str,
    **fields: object,
) -> DeployActionRequest:
    """One deploy action for `target_host`."""
    return DeployActionRequest.model_validate(
        {
            "target_node": target_host,
            "action": action,
            "release_id": release_id,
            **fields,
        }
    )


def _poll_terminal_status(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_host: str,
    base: str,
    release_id: str,
    budget_s: float,
    monotonic: Monotonic,
    sleep: Sleep,
    poll_s: float,
) -> DeployStatusReply:
    deadline = monotonic() + budget_s
    while True:
        try:
            reply = status_via_peer(
                client=client,
                controller=controller,
                target_host=target_host,
                target_peer_url=base,
                release_id=release_id,
            )
            if _terminal(reply):
                return reply
        except (httpx.HTTPError, ConnectionError, RuntimeError) as exc:
            _log.debug("Transient poll failure while waiting for %s: %s", target_host, exc)
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for peer deploy status on {target_host} ({release_id})"
            )
        sleep(poll_s)


def default_controller_from_host_home(
    host_home: Path,
    *,
    node: str,
    bearer_token: str | None = None,
    endpoints: dict[str, str] | None = None,
) -> PeerControllerConfig:
    layout = HostLayout(host_home.resolve())
    return PeerControllerConfig(
        node=node,
        host_home=layout.host_home,
        bearer_token=bearer_token,
        endpoints=endpoints,
    )
