from __future__ import annotations

import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEPLOY_BUNDLE_PATH = "/host-local/deploy-bundle"
DEPLOY_PREPARE_PATH = "/host-local/deploy-prepare"
DEPLOY_ACTIVATE_PATH = "/host-local/deploy-activate"
DEPLOY_STATUS_PATH = "/host-local/deploy-status"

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


def json_error(message: str, *, extra: dict[str, object] | None = None) -> bytes:
    body: dict[str, object] = {"error": message}
    if extra:
        body.update(extra)
    return json.dumps(body, separators=(",", ":")).encode("utf-8")
