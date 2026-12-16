from __future__ import annotations

import hashlib
import io
import json
import logging
import subprocess
import tarfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.native_process.code_version import first_parent_count
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord

from .contracts import Clock, HostLayout, Monotonic, Sleep
from .fs_ops import prune_backups
from .wire import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    ComponentName,
    DeployActionRequest,
    DeployPrepareRequest,
    ReleaseAnnouncement,
    SignedReleaseAnnouncement,
    sign_deploy_action,
    sign_release_announcement,
)

_log = logging.getLogger(__name__)
_TERMINAL_STATUSES = frozenset({"active", "rolled_back", "failed", "rolled_back_manual"})


@dataclass(frozen=True, slots=True)
class BundleArtifact:
    component: ComponentName
    path: Path
    sha256: str
    num_bytes: int


@dataclass(frozen=True, slots=True)
class PeerControllerConfig:
    node: str
    cluster: str
    host_home: Path
    sign: Callable[[bytes], bytes]
    signer_kind: Literal["operator", "node"] = "node"
    bearer_token: str | None = None
    endpoints: dict[str, str] | None = None


def _hash_file_streaming(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _append_release_record_to_tar_gz(
    raw_tar_bytes: bytes, *, commit_sha: str, code_version: int, committed_at: str
) -> bytes:
    """Wrap raw uncompressed tar bytes with .meiva-release.json and gzip-compress."""
    record_bytes = (
        ReleaseRecord(
            commit=commit_sha,
            code_version=code_version,
            committed_at=committed_at,
        )
        .to_json()
        .encode("utf-8")
    )

    out_buf = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(raw_tar_bytes), mode="r:*") as src_tf,
        tarfile.open(fileobj=out_buf, mode="w:gz") as dst_tf,
    ):
        has_record = False
        for member in src_tf.getmembers():
            if member.name.lstrip("./") == RELEASE_RECORD:
                has_record = True
            fileobj = src_tf.extractfile(member) if member.isfile() else None
            dst_tf.addfile(member, fileobj)
        if not has_record:
            info = tarfile.TarInfo(name=RELEASE_RECORD)
            info.size = len(record_bytes)
            info.mode = 0o644
            dst_tf.addfile(info, io.BytesIO(record_bytes))
    return out_buf.getvalue()


def _gzip_tar_bytes(raw_tar_bytes: bytes) -> bytes:
    out_buf = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(raw_tar_bytes), mode="r:*") as src_tf,
        tarfile.open(fileobj=out_buf, mode="w:gz") as dst_tf,
    ):
        for member in src_tf.getmembers():
            fileobj = src_tf.extractfile(member) if member.isfile() else None
            dst_tf.addfile(member, fileobj)
    return out_buf.getvalue()


def _commit_iso_utc(repo_path: Path, sha: str, *, fallback_iso: str) -> str:
    completed = subprocess.run(  # noqa: S603 - explicit git rev metadata lookup
        ["git", "-C", str(repo_path), "show", "-s", "--format=%cI", sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode == 0 and completed.stdout.strip():
        return datetime.fromisoformat(completed.stdout.strip()).astimezone(UTC).isoformat()
    return fallback_iso


def stage_release_artifacts(
    *,
    artifacts_root: Path,
    release_id: str,
    commit_sha: str,
    repo_path: Path,
    components: Sequence[ComponentName],
    archive_builder: Callable[[Path, str, str | None], bytes],
    clock: Clock,
    keep_artifacts: int = 3,
) -> dict[ComponentName, BundleArtifact]:
    release_dir = artifacts_root / release_id
    release_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[ComponentName, BundleArtifact] = {}

    for comp in components:
        dest = release_dir / f"{comp}.tar.gz"
        tmp = dest.with_suffix(".tar.gz.part")
        raw = archive_builder(repo_path, commit_sha, "ui/web" if comp == "web" else None)
        if comp == "backend":
            try:
                version = first_parent_count(repo_path, commit_sha)
            except Exception:
                version = 1
            gz_bytes = _append_release_record_to_tar_gz(
                raw,
                commit_sha=commit_sha,
                code_version=version,
                committed_at=_commit_iso_utc(
                    repo_path,
                    commit_sha,
                    fallback_iso=clock().astimezone(UTC).isoformat(),
                ),
            )
        else:
            gz_bytes = _gzip_tar_bytes(raw)
        _ = tmp.write_bytes(gz_bytes)
        _ = tmp.replace(dest)
        sha_hex, num_bytes = _hash_file_streaming(dest)
        artifacts[comp] = BundleArtifact(
            component=comp,
            path=dest,
            sha256=sha_hex,
            num_bytes=num_bytes,
        )

    _ = prune_backups(artifacts_root, keep=keep_artifacts, protected_names={release_id})
    return artifacts


def build_signed_announcement(
    *,
    controller: PeerControllerConfig,
    release_id: str,
    commit_sha: str,
    artifacts: dict[ComponentName, BundleArtifact],
    clock: Clock,
    mint_nonce: Callable[[], str],
    ttl_ms: int = 3_600_000,
) -> SignedReleaseAnnouncement:
    issued_ms = int(clock().timestamp() * 1000)
    backend_art = artifacts.get("backend")
    web_art = artifacts.get("web")
    ann = ReleaseAnnouncement(
        cluster=controller.cluster,
        release_id=release_id,
        commit_sha=commit_sha,
        backend_tar_sha256=None if backend_art is None else backend_art.sha256,
        backend_tar_bytes=0 if backend_art is None else backend_art.num_bytes,
        web_tar_sha256=None if web_art is None else web_art.sha256,
        web_tar_bytes=0 if web_art is None else web_art.num_bytes,
        components=tuple(artifacts.keys()),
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
) -> dict[str, object]:
    base = target_peer_url.rstrip("/")
    ann = signed_announcement.announcement

    prepare_payload = (
        DeployPrepareRequest(signed_announcement=signed_announcement, wait=True)
        .model_dump_json()
        .encode("utf-8")
    )
    _ = _post_json(
        client,
        f"{base}{DEPLOY_PREPARE_PATH}",
        prepare_payload,
        bearer_token=controller.bearer_token,
        peer_host=controller.node,
        timeout_s=prepare_timeout_s,
    )

    act_req = DeployActionRequest(
        cluster=controller.cluster,
        target_node=target_node,
        action="activate",
        release_id=ann.release_id,
        components=ann.components,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=web_health_timeout_s,
        force=force,
        source_node=controller.node,
        issued_at_ms=int(clock().timestamp() * 1000),
        nonce=mint_nonce(),
    )
    signed_act = sign_deploy_action(
        act_req,
        controller.sign,
        signer_kind=controller.signer_kind,
        signer_node=controller.node if controller.signer_kind == "node" else None,
    )
    _ = _post_json(
        client,
        f"{base}{DEPLOY_ACTIVATE_PATH}",
        signed_act.model_dump_json().encode("utf-8"),
        bearer_token=controller.bearer_token,
        peer_host=controller.node,
        timeout_s=30.0,
    )

    overall_budget = drain_timeout_s + health_timeout_s + web_health_timeout_s + 60.0
    deadline = monotonic() + overall_budget
    while True:
        status_req = DeployActionRequest(
            cluster=controller.cluster,
            target_node=target_node,
            action="status",
            release_id=ann.release_id,
            source_node=controller.node,
            issued_at_ms=int(clock().timestamp() * 1000),
            nonce=mint_nonce(),
        )
        signed_status = sign_deploy_action(
            status_req,
            controller.sign,
            signer_kind=controller.signer_kind,
            signer_node=controller.node if controller.signer_kind == "node" else None,
        )
        try:
            doc = _post_json(
                client,
                f"{base}{DEPLOY_STATUS_PATH}",
                signed_status.model_dump_json().encode("utf-8"),
                bearer_token=controller.bearer_token,
                peer_host=controller.node,
                timeout_s=5.0,
            )
            if doc.get("status") in _TERMINAL_STATUSES:
                return doc
        except (httpx.HTTPError, ConnectionError, RuntimeError) as exc:
            # Expected briefly while agent-host restarts during launchd activation.
            _log.debug("Transient poll failure while waiting for %s: %s", target_node, exc)
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for peer deploy status on {target_node} ({ann.release_id})"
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
