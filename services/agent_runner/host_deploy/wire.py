from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
    check_signature,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

from .fs_ops import write_text_atomic

RELEASE_ANNOUNCEMENT_DOMAIN = "meiva.deploy-release.v1"
DEPLOY_ACTION_DOMAIN = "meiva.deploy-action.v1"
MAX_DEPLOY_CLOCK_SKEW_MS = 300_000

DEPLOY_BUNDLE_PATH = "/host-local/deploy-bundle"
DEPLOY_PREPARE_PATH = "/host-local/deploy-prepare"
DEPLOY_ACTIVATE_PATH = "/host-local/deploy-activate"
DEPLOY_STATUS_PATH = "/host-local/deploy-status"

type HexDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type GitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
type SignatureHex = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
type ComponentName = Literal["backend", "web"]
type NonceStr = Annotated[str, Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")]
type ReleaseIdStr = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
]


class DeployWireError(ValueError):
    def __init__(self, message: str, *, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


class _StrictWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    def signing_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class ReleaseAnnouncement(_StrictWire):
    domain: Literal["meiva.deploy-release.v1"] = RELEASE_ANNOUNCEMENT_DOMAIN
    cluster: Annotated[str, Field(min_length=1)]
    release_id: ReleaseIdStr
    commit_sha: GitSha
    backend_tar_sha256: HexDigest | None = None
    backend_tar_bytes: Annotated[int, Field(ge=0)] = 0
    web_tar_sha256: HexDigest | None = None
    web_tar_bytes: Annotated[int, Field(ge=0)] = 0
    components: Annotated[tuple[ComponentName, ...], Field(min_length=1)]
    source_node: Annotated[str, Field(min_length=1)]
    issued_at_ms: Annotated[int, Field(gt=0)]
    expires_at_ms: Annotated[int, Field(gt=0)]
    nonce: NonceStr

    @model_validator(mode="after")
    def _validate_manifest(self) -> Self:
        if ".." in self.release_id:
            raise ValueError("release_id must not contain '..'")
        if len(set(self.components)) != len(self.components):
            raise ValueError("components must not repeat entries")
        if self.expires_at_ms <= self.issued_at_ms:
            raise ValueError("expires_at_ms must exceed issued_at_ms")
        if "backend" in self.components and (
            self.backend_tar_sha256 is None or self.backend_tar_bytes <= 0
        ):
            raise ValueError("backend component requires backend_tar_sha256 and positive bytes")
        if "web" in self.components and (self.web_tar_sha256 is None or self.web_tar_bytes <= 0):
            raise ValueError("web component requires web_tar_sha256 and positive bytes")
        return self


class SignedReleaseAnnouncement(_StrictWire):
    announcement: ReleaseAnnouncement
    signer_kind: Literal["operator", "node"]
    signer_node: Annotated[str, Field(min_length=1)] | None = None
    signature_hex: SignatureHex


class DeployPrepareRequest(_StrictWire):
    signed_announcement: SignedReleaseAnnouncement
    wait: bool = True
    force_rebuild: bool = False


class DeployActionRequest(_StrictWire):
    domain: Literal["meiva.deploy-action.v1"] = DEPLOY_ACTION_DOMAIN
    cluster: Annotated[str, Field(min_length=1)]
    target_node: Annotated[str, Field(min_length=1)]
    action: Literal["bundle", "activate", "status"]
    release_id: ReleaseIdStr
    component: ComponentName | None = None
    components: tuple[ComponentName, ...] = ()
    drain_timeout_s: float = 120.0
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    force: bool = False
    source_node: Annotated[str, Field(min_length=1)]
    issued_at_ms: Annotated[int, Field(gt=0)]
    nonce: NonceStr

    @model_validator(mode="after")
    def _validate_action_fields(self) -> Self:
        if ".." in self.release_id:
            raise ValueError("release_id must not contain '..'")
        if self.action == "bundle" and self.component is None:
            raise ValueError("bundle action requires component")
        if self.action == "activate":
            if not self.components:
                raise ValueError("activate action requires components")
            if len(set(self.components)) != len(self.components):
                raise ValueError("components must not repeat entries")
            if (
                self.drain_timeout_s < 0
                or self.health_timeout_s <= 0
                or self.web_health_timeout_s <= 0
            ):
                raise ValueError("timeouts must be valid positive numbers")
        return self


class SignedDeployAction(_StrictWire):
    request: DeployActionRequest
    signer_kind: Literal["operator", "node"]
    signer_node: Annotated[str, Field(min_length=1)] | None = None
    signature_hex: SignatureHex


class ReplayCache:
    """Bounded replay detector keyed by (nonce, release_id), optionally persisted to disk."""

    def __init__(
        self,
        *,
        persist_path: Path | None = None,
        max_entries: int = 2048,
        ttl_ms: int = MAX_DEPLOY_CLOCK_SKEW_MS * 2,
    ) -> None:
        self._persist_path = persist_path
        self._max_entries = max_entries
        self._ttl_ms = ttl_ms
        self._seen: dict[tuple[str, str], int] = {}
        self._load()

    def _load(self) -> None:
        if self._persist_path is None or not self._persist_path.is_file():
            return
        try:
            raw = object_of(json.loads, self._persist_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not is_object_dict(raw):
            return
        entries = raw.get("entries")
        if not is_object_list(entries):
            return
        for item in entries:
            if (
                is_object_list(item)
                and len(item) == 3
                and isinstance(item[0], str)
                and isinstance(item[1], str)
                and isinstance(item[2], int)
                and not isinstance(item[2], bool)
            ):
                self._seen[(item[0], item[1])] = item[2]

    def _flush(self) -> None:
        if self._persist_path is None:
            return
        rows = [[n, r, ts] for (n, r), ts in self._seen.items()]
        write_text_atomic(self._persist_path, json.dumps({"entries": rows}) + "\n", mode=0o600)

    def check_and_record(self, nonce: str, release_id: str, *, now_ms: int) -> None:
        cutoff = now_ms - self._ttl_ms
        stale = [key for key, ts in self._seen.items() if ts < cutoff]
        for key in stale:
            _ = self._seen.pop(key, None)
        key = (nonce, release_id)
        if key in self._seen:
            raise DeployWireError("replayed deploy request nonce", status=403)
        if len(self._seen) >= self._max_entries:
            oldest = min(self._seen.items(), key=lambda item: item[1])[0]
            _ = self._seen.pop(oldest, None)
        self._seen[key] = now_ms
        self._flush()


def _check_skew(issued_at_ms: int, now_ms: int) -> None:
    if abs(now_ms - issued_at_ms) > MAX_DEPLOY_CLOCK_SKEW_MS:
        raise DeployWireError("deploy request timestamp outside allowed clock skew", status=403)


def _verify_signer(
    *,
    signer_kind: Literal["operator", "node"],
    signer_node: str | None,
    source_node: str,
    payload: bytes,
    signature_hex: str,
    trust: ClusterTrust,
    allowed_nodes: Collection[str] | None,
) -> str:
    if signer_kind == "operator":
        key = trust.operator_key
        identity = "operator"
    else:
        if signer_node is None or signer_node != source_node:
            raise DeployWireError("node signature requires matching signer_node", status=403)
        if allowed_nodes is not None and signer_node not in allowed_nodes:
            raise DeployWireError("signer node is not in deploy.controller_nodes", status=403)
        try:
            key = trust.require_active(signer_node)
        except PeerContractError as exc:
            raise DeployWireError(str(exc), status=403) from exc
        identity = signer_node
    try:
        check_signature(verify_ed25519, key, payload, bytes.fromhex(signature_hex))
    except (PeerContractError, ValueError) as exc:
        raise DeployWireError("invalid deploy signature", status=403) from exc
    return identity


def sign_release_announcement(
    announcement: ReleaseAnnouncement,
    sign: Callable[[bytes], bytes],
    *,
    signer_kind: Literal["operator", "node"],
    signer_node: str | None = None,
) -> SignedReleaseAnnouncement:
    sig = sign(announcement.signing_bytes())
    return SignedReleaseAnnouncement(
        announcement=announcement,
        signer_kind=signer_kind,
        signer_node=signer_node,
        signature_hex=sig.hex(),
    )


def verify_release_announcement(
    signed: SignedReleaseAnnouncement,
    *,
    trust: ClusterTrust,
    controller_nodes: Collection[str],
    clock: Callable[[], datetime],
    replay_cache: ReplayCache,
) -> ReleaseAnnouncement:
    ann = signed.announcement
    if ann.cluster != trust.cluster_id:
        raise DeployWireError("release announcement belongs to another cluster", status=403)
    now_ms = int(clock().timestamp() * 1000)
    _check_skew(ann.issued_at_ms, now_ms)
    if now_ms > ann.expires_at_ms:
        raise DeployWireError("release announcement has expired", status=403)
    _ = _verify_signer(
        signer_kind=signed.signer_kind,
        signer_node=signed.signer_node,
        source_node=ann.source_node,
        payload=ann.signing_bytes(),
        signature_hex=signed.signature_hex,
        trust=trust,
        allowed_nodes=controller_nodes,
    )
    replay_cache.check_and_record(ann.nonce, ann.release_id, now_ms=now_ms)
    return ann


def sign_deploy_action(
    request: DeployActionRequest,
    sign: Callable[[bytes], bytes],
    *,
    signer_kind: Literal["operator", "node"],
    signer_node: str | None = None,
) -> SignedDeployAction:
    sig = sign(request.signing_bytes())
    return SignedDeployAction(
        request=request,
        signer_kind=signer_kind,
        signer_node=signer_node,
        signature_hex=sig.hex(),
    )


def verify_deploy_action(
    signed: SignedDeployAction,
    *,
    expected_action: Literal["bundle", "activate", "status"],
    local_node: str,
    trust: ClusterTrust,
    allowed_nodes: Collection[str] | None,
    clock: Callable[[], datetime],
    replay_cache: ReplayCache,
) -> DeployActionRequest:
    req = signed.request
    if req.action != expected_action:
        raise DeployWireError("deploy action mismatch", status=400)
    if req.cluster != trust.cluster_id or req.target_node != local_node:
        raise DeployWireError("deploy request addresses another cluster or node", status=403)
    now_ms = int(clock().timestamp() * 1000)
    _check_skew(req.issued_at_ms, now_ms)
    _ = _verify_signer(
        signer_kind=signed.signer_kind,
        signer_node=signed.signer_node,
        source_node=req.source_node,
        payload=req.signing_bytes(),
        signature_hex=signed.signature_hex,
        trust=trust,
        allowed_nodes=allowed_nodes,
    )
    replay_cache.check_and_record(req.nonce, req.release_id, now_ms=now_ms)
    return req


def json_error(message: str, *, extra: Mapping[str, object] | None = None) -> bytes:
    body: dict[str, object] = {"error": message}
    if extra:
        body.update(extra)
    return json.dumps(body, separators=(",", ":")).encode("utf-8")
