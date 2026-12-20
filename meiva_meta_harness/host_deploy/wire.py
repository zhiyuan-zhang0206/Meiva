from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError

DEPLOY_BUNDLE_PATH = "/host-local/deploy-bundle"
DEPLOY_PREPARE_PATH = "/host-local/deploy-prepare"
DEPLOY_ACTIVATE_PATH = "/host-local/deploy-activate"
DEPLOY_STATUS_PATH = "/host-local/deploy-status"
MAX_DEPLOY_REPLY_BYTES = 1 << 20

type DeployAction = Literal["bundle", "activate", "status"]

type HexDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type GitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
type ReleaseIdStr = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
]


class DeployWireError(ValueError):
    def __init__(self, message: str, *, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


class _StrictWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _ReplyWire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DeployStageRecord(_ReplyWire):
    leg: str
    name: str
    started_at: str
    ended_at: str
    duration_s: float
    status: str
    meta: dict[str, JsonValue]


class DeployPruneRecord(_ReplyWire):
    status: str
    prune_s: float | None = None
    removed: dict[str, list[str]]


class DeployErrorReply(_ReplyWire):
    error: str
    release_id: ReleaseIdStr | None = None


def deploy_status_error(status: int, body: bytes) -> PeerHTTPStatusError:
    # The deploy envelope also accepts the listener's error-only response.
    try:
        reply = DeployErrorReply.model_validate_json(body)
    except ValidationError:
        detail = body.decode("utf-8", errors="replace").strip()
    else:
        detail = reply.error
    return PeerHTTPStatusError(status, body, detail=detail or None)


class ReleaseAnnouncement(_StrictWire):
    release_id: ReleaseIdStr
    commit_sha: GitSha
    bundle_sha256: HexDigest
    bundle_bytes: Annotated[int, Field(gt=0)]
    delta_bundle_sha256: HexDigest | None = None
    delta_bundle_bytes: Annotated[int, Field(ge=0)] = 0
    base_release_id: ReleaseIdStr | None = None
    source_node: Annotated[str, Field(min_length=1)]

    @model_validator(mode="after")
    def _validate_manifest(self) -> Self:
        if ".." in self.release_id:
            raise ValueError("release_id must not contain '..'")
        if self.delta_bundle_sha256 is not None and (
            self.delta_bundle_bytes <= 0 or self.base_release_id is None
        ):
            raise ValueError("delta bundle requires positive bytes and base_release_id")
        return self


class DeployPrepareRequest(_StrictWire):
    announcement: ReleaseAnnouncement
    wait: bool = True
    force_rebuild: bool = False


class DeployActionRequest(_StrictWire):
    target_node: Annotated[str, Field(min_length=1)]
    action: DeployAction
    release_id: ReleaseIdStr
    bundle_kind: Literal["full", "delta"] = "full"
    drain_timeout_s: float = 120.0
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    force: bool = False

    @model_validator(mode="after")
    def _validate_action_fields(self) -> Self:
        if ".." in self.release_id:
            raise ValueError("release_id must not contain '..'")
        if self.action == "activate" and (
            self.drain_timeout_s < 0 or self.health_timeout_s <= 0 or self.web_health_timeout_s <= 0
        ):
            raise ValueError("timeouts must be valid positive numbers")
        return self


class DeployPrepareReply(_ReplyWire):
    release_id: ReleaseIdStr
    status: str
    commit_sha: GitSha
    message: str
    stages: tuple[DeployStageRecord, ...] | None = None
    timings: dict[str, float] | None = None
    cache_hits: tuple[str, ...] | None = None
    bundle_kind: Literal["full", "delta"] | None = None


class DeployActivateReply(_StrictWire):
    release_id: ReleaseIdStr
    status: Literal["scheduled"] = "scheduled"
    deploy_label: str
    plist_path: str
    message: str


class DeployStatusReply(_ReplyWire):
    release_id: ReleaseIdStr
    status: str
    current_target: str | None
    previous_target: str | None
    message: str
    updated_at: str
    commit_sha: str | None = None
    ok: bool | None = None
    deploy_label: str | None = None
    bundle_kind: Literal["full", "delta"] | None = None
    cache_hits: tuple[str, ...] | None = None
    skipped_components: tuple[str, ...] | None = None
    web_unchanged: bool | None = None
    stages: tuple[DeployStageRecord, ...] | None = None
    timings: dict[str, float] | None = None
    prune: DeployPruneRecord | None = None
    prune_pending: bool | None = None
    restarted_services: tuple[str, ...] | None = None
    skipped_services: tuple[str, ...] | None = None
    failed_service: str | None = None
    quiesced: bool | None = None
    host_downtime_external_s: float | None = None
    host_downtime_internal_s: float | None = None
    changed_paths_count: int | None = None
    host_plist_reloaded: bool | None = None


def verify_deploy_action(
    request: DeployActionRequest,
    *,
    expected_action: DeployAction,
    local_node: str,
) -> DeployActionRequest:
    if request.action != expected_action:
        raise DeployWireError("deploy action mismatch", status=400)
    if request.target_node != local_node:
        raise DeployWireError("deploy request addresses another node", status=403)
    return request


def deploy_error(message: str, *, release_id: str | None = None) -> bytes:
    return (
        DeployErrorReply(error=message, release_id=release_id)
        .model_dump_json(exclude_none=True)
        .encode("utf-8")
    )
