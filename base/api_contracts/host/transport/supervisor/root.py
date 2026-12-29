"""Wire contracts for the resident `meiva-root` host supervisor daemon."""

from __future__ import annotations

from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_ROOT_PORT: Final[int] = 18283

ROOT_STATUS_PATH: Final[str] = "/root/v1/status"
ROOT_STOP_PATH: Final[str] = "/root/v1/stop"
ROOT_START_PATH: Final[str] = "/root/v1/start"
ROOT_STAGE_PATH: Final[str] = "/root/v1/stage"
ROOT_ACTIVATE_PATH: Final[str] = "/root/v1/activate"

ROOT_RELEASE_SHA_HEADER: Final[str] = "X-Meiva-Release-Sha"
ROOT_RELEASE_ID_HEADER: Final[str] = "X-Meiva-Release-Id"

type RootReleaseId = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
]
type RootNonNegativeSeconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]
type RootPositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class _RootWire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


# meiva:note
# `degraded` in a reply names what does not work on a host whose core serves, one line each: a side
# service of the Host, an Agent it could not start, the web, a sidecar or a bridge. It never makes
# an operation fail, and whoever asked is shown every line. A reply with nothing to say leaves the
# field out, so it is the same bytes a client of an earlier release knows.
def _nothing(lines: tuple[str, ...]) -> bool:
    return not lines


class RootErrorReply(_RootWire):
    """Error envelope returned by `/root/v1/*` on HTTP error responses."""

    error: str


class RootServiceState(_RootWire):
    """Observed supervisor state for one managed service or external bridge."""

    name: str
    label: str
    running: bool
    pid: int | None = None


class RootStatusReply(_RootWire):
    """Snapshot returned by `GET /root/v1/status`."""

    node: str
    root_pid: int
    root_sha: str | None
    current_release: str | None
    previous_release: str | None
    host_healthy: bool
    web_healthy: bool
    services: tuple[RootServiceState, ...]
    bridges: tuple[RootServiceState, ...]
    degraded: tuple[str, ...] = Field(default=(), exclude_if=_nothing)


class RootLifecycleRequest(_RootWire):
    """Request body for `POST /root/v1/stop` and `POST /root/v1/start`."""

    include_bridges: bool = True
    drain_timeout_s: RootNonNegativeSeconds = 120.0
    health_timeout_s: RootPositiveSeconds = 180.0
    web_health_timeout_s: RootPositiveSeconds = 30.0


class RootLifecycleReply(_RootWire):
    """Response body for `POST /root/v1/stop` and `POST /root/v1/start`."""

    node: str
    ok: bool
    action: Literal["stop", "start"]
    stopped_or_started: tuple[str, ...]
    degraded: tuple[str, ...] = Field(default=(), exclude_if=_nothing)
    error: str | None = None


class RootStageReply(_RootWire):
    """Response body for `POST /root/v1/stage`."""

    node: str
    ok: bool
    release_id: str
    sha: str
    staged_bridges: tuple[str, ...] = ()
    error: str | None = None


class RootActivateRequest(_RootWire):
    """Request body for `POST /root/v1/activate`."""

    release_id: RootReleaseId
    include_bridges: bool = True
    force: bool = False
    drain_timeout_s: RootNonNegativeSeconds = 120.0
    health_timeout_s: RootPositiveSeconds = 180.0
    web_health_timeout_s: RootPositiveSeconds = 30.0

    @model_validator(mode="after")
    def _reject_parent_segment(self) -> Self:
        if ".." in self.release_id:
            raise ValueError("release_id must not contain '..'")
        return self


class RootActivateReply(_RootWire):
    """Response body for `POST /root/v1/activate`."""

    node: str
    ok: bool
    release_id: str
    current_release: str | None
    previous_release: str | None
    restarted_services: tuple[str, ...] = ()
    restarted_bridges: tuple[str, ...] = ()
    degraded: tuple[str, ...] = Field(default=(), exclude_if=_nothing)
    error: str | None = None


__all__ = [
    "DEFAULT_ROOT_PORT",
    "ROOT_ACTIVATE_PATH",
    "ROOT_RELEASE_ID_HEADER",
    "ROOT_RELEASE_SHA_HEADER",
    "ROOT_STAGE_PATH",
    "ROOT_START_PATH",
    "ROOT_STATUS_PATH",
    "ROOT_STOP_PATH",
    "RootActivateReply",
    "RootActivateRequest",
    "RootErrorReply",
    "RootLifecycleReply",
    "RootLifecycleRequest",
    "RootNonNegativeSeconds",
    "RootPositiveSeconds",
    "RootReleaseId",
    "RootServiceState",
    "RootStageReply",
    "RootStatusReply",
]
