from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.native_process.loaded_commit import ReleaseRecord

from .contracts import (
    AWAITING_COMMIT,
    Clock,
    HostLayout,
    Monotonic,
    Sleep,
    SubprocessRunner,
    rollback_run_id,
)
from .deploy_timings import StageRecorder
from .fs_ops import prune_backups
from .git_store import BundleInfo, StagedBundles, stage_controller_git_bundles
from .wire import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_DECIDE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    DeployAction,
    DeployActionRequest,
    DeployPrepareRequest,
    ReleaseAnnouncement,
    SignedDeployAction,
    SignedReleaseAnnouncement,
    sign_deploy_action,
    sign_release_announcement,
)

_log = logging.getLogger(__name__)
_TERMINAL_STATUSES = frozenset({"active", "rolled_back", "failed", "rolled_back_manual"})


def _terminal(doc: dict[str, object]) -> bool:
    return doc.get("status") in _TERMINAL_STATUSES


def _terminal_or_awaiting(doc: dict[str, object]) -> bool:
    return _terminal(doc) or doc.get("phase") == AWAITING_COMMIT


@dataclass(frozen=True, slots=True)
class PeerControllerConfig:
    node: str
    cluster: str
    host_home: Path
    sign: Callable[[bytes], bytes]
    signer_kind: Literal["operator", "node"] = "node"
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


def build_signed_announcement(
    *,
    controller: PeerControllerConfig,
    release_id: str,
    commit_sha: str,
    bundles: StagedBundles,
    base_release_id: str | None,
    clock: Clock,
    mint_nonce: Callable[[], str],
    ttl_ms: int = 3_600_000,
) -> SignedReleaseAnnouncement:
    issued_ms = int(clock().timestamp() * 1000)
    delta = bundles.delta
    ann = ReleaseAnnouncement(
        cluster=controller.cluster,
        release_id=release_id,
        commit_sha=commit_sha,
        bundle_sha256=bundles.full.sha256,
        bundle_bytes=bundles.full.size_bytes,
        delta_bundle_sha256=None if delta is None else delta.sha256,
        delta_bundle_bytes=0 if delta is None else delta.size_bytes,
        base_release_id=base_release_id if delta is not None else None,
        source_node=controller.node,
        issued_at_ms=issued_ms,
        expires_at_ms=issued_ms + ttl_ms,
        nonce=mint_nonce(),
    )
    return sign_release_announcement(
        ann,
        controller.sign,
        signer_kind=controller.signer_kind,
        signer_node=controller.node if controller.signer_kind == "node" else None,
    )


def _post_json(
    client: httpx.Client,
    url: str,
    payload: bytes,
    *,
    bearer_token: str | None,
    peer_host: str,
    timeout_s: float,
) -> dict[str, object]:
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    headers["X-Meiva-Peer-Host"] = peer_host
    response = client.post(url, content=payload, headers=headers, timeout=timeout_s)
    if response.status_code != 200:
        detail = response.text.strip()
        raise (
            PeerHTTPStatusError(response.status_code)
            if not detail
            else RuntimeError(f"HTTP {response.status_code} from {url}: {detail}")
        )
    parsed = object_of(json.loads, response.text)
    if not is_object_dict(parsed):
        raise ValueError(f"Expected JSON object from {url}")
    return dict(parsed)


def prepare_target_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_node: str,
    target_peer_url: str,
    signed_announcement: SignedReleaseAnnouncement,
    prepare_timeout_s: float = 600.0,
    force_rebuild: bool = False,
    recorder: StageRecorder | None = None,
) -> dict[str, object]:
    """Ask the target to fetch the release bundle, materialize it and build pooled deps."""
    prepare_doc = DeployPrepareRequest(
        signed_announcement=signed_announcement, wait=True, force_rebuild=force_rebuild
    ).model_dump(mode="json")
    if not force_rebuild:
        # Older targets reject unknown keys, so the flag is only sent when it is set.
        del prepare_doc["force_rebuild"]
    with _scope(recorder, "prepare", target=target_node):
        prepared = _post_json(
            client,
            f"{target_peer_url.rstrip('/')}{DEPLOY_PREPARE_PATH}",
            json.dumps(prepare_doc).encode("utf-8"),
            bearer_token=controller.bearer_token,
            peer_host=controller.node,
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
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    poll_s: float = 0.5,
    recorder: StageRecorder | None = None,
    commit_timeout_s: float | None = None,
) -> dict[str, object]:
    """Trigger activation of a prepared release and poll until its status is terminal.

    With `commit_timeout_s` the target holds a healthy release for `decide_via_peer`; the poll then
    also ends when the target reports the `awaiting_commit` phase.
    """
    base = target_peer_url.rstrip("/")
    signed_act = _signed_action(
        controller,
        target_node,
        "activate",
        release_id,
        clock=clock,
        mint_nonce=mint_nonce,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
        force=force,
        commit_timeout_s=commit_timeout_s,
    )
    with _scope(recorder, "activate_trigger", target=target_node):
        _ = _post_json(
            client,
            f"{base}{DEPLOY_ACTIVATE_PATH}",
            signed_act.model_dump_json().encode("utf-8"),
            bearer_token=controller.bearer_token,
            peer_host=controller.node,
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
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            mint_nonce=mint_nonce,
            poll_s=poll_s,
            done=_terminal if commit_timeout_s is None else _terminal_or_awaiting,
        )


def status_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_host: str,
    target_peer_url: str,
    release_id: str,
    clock: Clock,
    mint_nonce: Callable[[], str],
) -> dict[str, object]:
    signed = _signed_action(
        controller, target_host, "status", release_id, clock=clock, mint_nonce=mint_nonce
    )
    return _post_json(
        client,
        f"{target_peer_url.rstrip('/')}{DEPLOY_STATUS_PATH}",
        signed.model_dump_json().encode("utf-8"),
        bearer_token=controller.bearer_token,
        peer_host=controller.node,
        timeout_s=5.0,
    )


def decide_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_host: str,
    target_peer_url: str,
    release_id: str,
    decision: Literal["commit", "rollback", "rollback_committed", "prune"],
    budget_s: float,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    poll_s: float = 0.5,
    recorder: StageRecorder | None = None,
    drain_timeout_s: float = 120.0,
    health_timeout_s: float = 30.0,
    web_health_timeout_s: float = 30.0,
) -> dict[str, object]:
    """Send a fleet command and read the result independently of commit or rollback delivery."""
    base = target_peer_url.rstrip("/")
    signed = _signed_action(
        controller,
        target_host,
        decision,
        release_id,
        clock=clock,
        mint_nonce=mint_nonce,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
    )
    with _scope(recorder, decision, target=target_host):
        try:
            reply = _post_json(
                client,
                f"{base}{DEPLOY_DECIDE_PATH}",
                signed.model_dump_json().encode("utf-8"),
                bearer_token=controller.bearer_token,
                peer_host=controller.node,
                timeout_s=budget_s if decision == "prune" else 30.0,
            )
        except (httpx.HTTPError, ConnectionError, RuntimeError) as exc:
            if decision == "prune" or (
                decision == "rollback_committed"
                and isinstance(exc, (PeerHTTPStatusError, RuntimeError))
            ):
                raise
            _log.warning("Could not confirm %s delivery to %s: %s", decision, target_host, exc)
        else:
            if decision == "prune":
                return reply
        return _poll_terminal_status(
            client=client,
            controller=controller,
            target_host=target_host,
            base=base,
            release_id=rollback_run_id(release_id)
            if decision == "rollback_committed"
            else release_id,
            budget_s=budget_s,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            mint_nonce=mint_nonce,
            poll_s=poll_s,
            done=_terminal_or_staged if decision == "rollback" else _terminal,
        )


def _terminal_or_staged(doc: dict[str, object]) -> bool:
    return _terminal(doc) or doc.get("status") == "staged"


def deploy_target_via_peer(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_node: str,
    target_peer_url: str,
    signed_announcement: SignedReleaseAnnouncement,
    drain_timeout_s: float,
    health_timeout_s: float,
    web_health_timeout_s: float,
    force: bool,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    prepare_timeout_s: float = 600.0,
    poll_s: float = 0.5,
    force_rebuild: bool = False,
    recorder: StageRecorder | None = None,
) -> dict[str, object]:
    _ = prepare_target_via_peer(
        client=client,
        controller=controller,
        target_node=target_node,
        target_peer_url=target_peer_url,
        signed_announcement=signed_announcement,
        prepare_timeout_s=prepare_timeout_s,
        force_rebuild=force_rebuild,
        recorder=recorder,
    )
    return activate_and_wait_via_peer(
        client=client,
        controller=controller,
        target_node=target_node,
        target_peer_url=target_peer_url,
        release_id=signed_announcement.announcement.release_id,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
        force=force,
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        mint_nonce=mint_nonce,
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
    recorder: StageRecorder | None, prepared: dict[str, object], target_node: str
) -> None:
    """Report the target-observed bundle fetch as the controller's upload time for this host."""
    if recorder is None:
        return
    fetched = _bundle_fetch_seconds(prepared.get("stages"))
    if fetched:
        recorder.add(
            "bundle_upload",
            duration_s=max(fetched),
            target=target_node,
            source="target_bundle_fetch",
        )


def _bundle_fetch_seconds(stages: object) -> list[float]:
    if not is_object_list(stages):
        return []
    found: list[float] = []
    for stage in stages:
        if is_object_dict(stage) and stage.get("name") == "bundle_fetch":
            duration = stage.get("duration_s")
            if isinstance(duration, int | float):
                found.append(float(duration))
    return found


def _signed_action(
    controller: PeerControllerConfig,
    target_host: str,
    action: DeployAction,
    release_id: str,
    *,
    clock: Clock,
    mint_nonce: Callable[[], str],
    **fields: object,
) -> SignedDeployAction:
    """One deploy action from the controller to `target_host`, signed."""
    request = DeployActionRequest.model_validate(
        {
            "cluster": controller.cluster,
            "target_node": target_host,
            "action": action,
            "release_id": release_id,
            "source_node": controller.node,
            "issued_at_ms": int(clock().timestamp() * 1000),
            "nonce": mint_nonce(),
            **fields,
        }
    )
    return sign_deploy_action(
        request,
        controller.sign,
        signer_kind=controller.signer_kind,
        signer_node=controller.node if controller.signer_kind == "node" else None,
    )


def _poll_terminal_status(
    *,
    client: httpx.Client,
    controller: PeerControllerConfig,
    target_host: str,
    base: str,
    release_id: str,
    budget_s: float,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    mint_nonce: Callable[[], str],
    poll_s: float,
    done: Callable[[dict[str, object]], bool] = _terminal,
) -> dict[str, object]:
    deadline = monotonic() + budget_s
    while True:
        try:
            doc = status_via_peer(
                client=client,
                controller=controller,
                target_host=target_host,
                target_peer_url=base,
                release_id=release_id,
                clock=clock,
                mint_nonce=mint_nonce,
            )
            if done(doc):
                return doc
        except (httpx.HTTPError, ConnectionError, RuntimeError) as exc:
            # Expected briefly while agent-host restarts during launchd activation.
            _log.debug("Transient poll failure while waiting for %s: %s", target_host, exc)
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for peer deploy status on {target_host} ({release_id})"
            )
        sleep(poll_s)


def default_controller_from_host_home(
    host_home: Path,
    *,
    sign: Callable[[bytes], bytes],
    node: str,
    cluster: str,
    bearer_token: str | None = None,
    endpoints: dict[str, str] | None = None,
) -> PeerControllerConfig:
    layout = HostLayout(host_home.resolve())
    return PeerControllerConfig(
        node=node,
        cluster=cluster,
        host_home=layout.host_home,
        sign=sign,
        signer_kind="node",
        bearer_token=bearer_token,
        endpoints=endpoints,
    )
