# meiva:note
# Wire contracts for cross-host desktop MCP forwarding (`chrome` and `computer`) across
# the local `desktop-peer.sock` door and the authenticated `:18282` `/peer/desktop-mcp` route.

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.host.boundary.json_values import is_object_dict

DESKTOP_MCP_PEER_PATH: Final[str] = "/peer/desktop-mcp"
DESKTOP_MCP_STAGE_DIR_NAME: Final[str] = "desktop-mcp-stage"
DESKTOP_MCP_MAX_TRANSFER_BYTES: Final[int] = 20 * 1024 * 1024
DESKTOP_MCP_MAX_B64_CHARS: Final[int] = ((DESKTOP_MCP_MAX_TRANSFER_BYTES + 2) // 3) * 4
DESKTOP_MCP_PEER_BODY_LIMIT: Final[int] = 40 * 1024 * 1024
# Keep the Host peer RPC slightly inside the local socket timeout, and both inside the
# 60s MCP bridge timeout so callers receive structured errors instead of raw EOF/timeout.
DESKTOP_MCP_PEER_TIMEOUT_S: Final[float] = 50.0
DESKTOP_MCP_LOCAL_TIMEOUT_S: Final[float] = 55.0
DESKTOP_MCP_SIDECAR_TIMEOUT_S: Final[float] = 45.0
DESKTOP_MCP_CALLER_LOOKUP_TIMEOUT_S: Final[float] = 1.0
# A lookup carries just an agent UUID or a short label. Skip metadata parsing for uploads.
DESKTOP_MCP_CALLER_LOOKUP_LINE_LIMIT: Final[int] = 16 * 1024
HOST_PARAM_NAME: Final[str] = "host"
HOST_PARAM_SCHEMA: Final[dict[str, object]] = {
    "type": "string",
    "description": "Optional target host name in the Meiva fleet. Omit to run on the local host.",
}

DesktopMcpService = Literal["chrome", "computer"]
# The computer tools whose reply can name one saved capture, which then travels with a peer's reply.
SNAPSHOT_TOOLS: Final[frozenset[str]] = frozenset({"snapshot", "batch"})

_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")
_ARTIFACT_STAMP_RE = re.compile(r"^\d{8}T\d{12}$")
_MAX_HOST_LEN = 128
_MAX_FILENAME_LEN = 255
_MAX_TARGET_PATH_LEN = 1024


def validate_host_arg(raw: object) -> str:
    """Validate an explicit fleet `host` argument; reject non-strings, blanks, whitespace, and control chars."""
    if not isinstance(raw, str):
        raise TypeError("host must be a non-empty string")
    if not raw or len(raw) > _MAX_HOST_LEN:
        raise ValueError(f"host must be between 1 and {_MAX_HOST_LEN} characters")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("host must not contain whitespace or control characters")
    return raw


def validate_transfer_filename(name: str) -> str:
    """Validate a single basename suitable for staging inside a target host's private temp dir."""
    if not name or len(name) > _MAX_FILENAME_LEN:
        raise ValueError(f"transfer filename must be between 1 and {_MAX_FILENAME_LEN} characters")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError("transfer filename must be a plain basename")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise ValueError("transfer filename must not contain control characters")
    return name


def with_host_property(schema: Mapping[str, object]) -> dict[str, object]:
    """Return a shallow copy of an MCP JSON schema with the optional `host` property advertised."""
    updated = dict(schema)
    raw_props = updated.get("properties")
    props = dict(raw_props) if is_object_dict(raw_props) else {}
    props[HOST_PARAM_NAME] = dict(HOST_PARAM_SCHEMA)
    updated["properties"] = props
    return updated


def _validate_capture_ext(ext: str | None) -> None:
    if ext is not None and _SAFE_EXT_RE.fullmatch(ext) is None:
        raise ValueError("capture_file_ext must match '.<ext>' with 1-10 alphanumeric characters")


def validate_capture_target_path(raw: str) -> str:
    """Validate a portable screenshot target path (`~/...` or absolute `/...`, no traversal)."""
    if not raw or len(raw) > _MAX_TARGET_PATH_LEN or "\x00" in raw:
        raise ValueError("capture_target_path must be a non-empty path without NUL bytes")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("capture_target_path must not contain control characters")
    if raw.startswith("~/"):
        rel = PurePosixPath(raw[2:])
        if rel.is_absolute() or not rel.parts or ".." in rel.parts:
            raise ValueError("capture_target_path '~/' path must stay inside the home directory")
        return "~/" + rel.as_posix()
    parsed = PurePosixPath(raw)
    if not parsed.is_absolute() or ".." in parsed.parts:
        raise ValueError("capture_target_path must be '~/...' or an absolute path without '..'")
    return parsed.as_posix()


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class DesktopFilePayload(_Wire):
    """Base64-encoded regular file payload capped at `DESKTOP_MCP_MAX_TRANSFER_BYTES`."""

    name: Annotated[str, Field(min_length=1, max_length=_MAX_FILENAME_LEN)]
    content_b64: Annotated[str, Field(max_length=DESKTOP_MCP_MAX_B64_CHARS)]

    @model_validator(mode="after")
    def _validate_payload(self) -> Self:
        _ = validate_transfer_filename(self.name)
        _ = decode_file_payload(self)
        return self


def encode_file_payload(name: str, data: bytes) -> DesktopFilePayload:
    """Encode raw bytes into a validated `DesktopFilePayload`, failing fast above the transfer cap."""
    safe_name = validate_transfer_filename(name)
    if len(data) > DESKTOP_MCP_MAX_TRANSFER_BYTES:
        raise ValueError(
            f"file {safe_name!r} exceeds the {DESKTOP_MCP_MAX_TRANSFER_BYTES} byte transfer limit"
        )
    return DesktopFilePayload(
        name=safe_name,
        content_b64=base64.b64encode(data).decode("ascii"),
    )


def decode_file_payload(payload: DesktopFilePayload) -> bytes:
    """Decode and strictly verify a `DesktopFilePayload`'s base64 bytes and size cap."""
    try:
        data = base64.b64decode(payload.content_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError(f"invalid base64 payload for {payload.name!r}") from exc
    if len(data) > DESKTOP_MCP_MAX_TRANSFER_BYTES:
        raise ValueError(
            f"file {payload.name!r} exceeds the {DESKTOP_MCP_MAX_TRANSFER_BYTES} byte transfer limit"
        )
    return data


def _check_request_invariants(
    *,
    service: DesktopMcpService,
    tool: str,
    args: Mapping[str, object],
    upload_file: DesktopFilePayload | None,
    capture_file_ext: str | None,
    capture_target_path: str | None,
) -> None:
    if HOST_PARAM_NAME in args:
        raise ValueError("nested 'host' forwarding is forbidden on a remote call")
    if upload_file is not None and not (service == "chrome" and tool == "upload_file"):
        raise ValueError("upload_file is only allowed for chrome.upload_file")
    if capture_file_ext is not None:
        if not (service == "chrome" and tool == "take_screenshot"):
            raise ValueError("capture_file_ext is only allowed for chrome.take_screenshot")
        _validate_capture_ext(capture_file_ext)
    if capture_target_path is not None:
        if not (service == "chrome" and tool == "take_screenshot"):
            raise ValueError("capture_target_path is only allowed for chrome.take_screenshot")
        _ = validate_capture_target_path(capture_target_path)


class DesktopForwardRequest(_Wire):
    """Request sent by a local desktop MCP daemon to `meiva.host` over `desktop-peer.sock`."""

    target_host: Annotated[str, Field(min_length=1, max_length=_MAX_HOST_LEN)]
    service: DesktopMcpService
    tool: Annotated[str, Field(min_length=1, max_length=256)]
    args: dict[str, object]
    agent_id: UUID | None = None
    caller_alias: Annotated[int, Field(ge=0)] | None = None
    caller_label: Annotated[str, Field(max_length=256)] | None = None
    upload_file: DesktopFilePayload | None = None
    capture_file_ext: Annotated[str, Field(min_length=1, max_length=16)] | None = None
    capture_target_path: (
        Annotated[str, Field(min_length=1, max_length=_MAX_TARGET_PATH_LEN)] | None
    ) = None

    @model_validator(mode="after")
    def _validate_request(self) -> Self:
        _ = validate_host_arg(self.target_host)
        _check_request_invariants(
            service=self.service,
            tool=self.tool,
            args=self.args,
            upload_file=self.upload_file,
            capture_file_ext=self.capture_file_ext,
            capture_target_path=self.capture_target_path,
        )
        return self


class DesktopPeerRequest(_Wire):
    """Authenticated peer request sent between Hosts over `POST /peer/desktop-mcp`."""

    source_host: Annotated[str, Field(min_length=1, max_length=_MAX_HOST_LEN)]
    target_host: Annotated[str, Field(min_length=1, max_length=_MAX_HOST_LEN)]
    service: DesktopMcpService
    tool: Annotated[str, Field(min_length=1, max_length=256)]
    args: dict[str, object]
    agent_id: UUID | None = None
    caller_alias: Annotated[int, Field(ge=0)] | None = None
    caller_label: Annotated[str, Field(max_length=256)] | None = None
    upload_file: DesktopFilePayload | None = None
    capture_file_ext: Annotated[str, Field(min_length=1, max_length=16)] | None = None
    capture_target_path: (
        Annotated[str, Field(min_length=1, max_length=_MAX_TARGET_PATH_LEN)] | None
    ) = None

    @model_validator(mode="after")
    def _validate_request(self) -> Self:
        _ = validate_host_arg(self.source_host)
        _ = validate_host_arg(self.target_host)
        _check_request_invariants(
            service=self.service,
            tool=self.tool,
            args=self.args,
            upload_file=self.upload_file,
            capture_file_ext=self.capture_file_ext,
            capture_target_path=self.capture_target_path,
        )
        return self


class DesktopCallerLookupRequest(_Wire):
    """Local-only `desktop-peer.sock` request resolving caller display metadata."""

    op: Literal["lookup_caller"]
    agent_id: UUID


class DesktopCallerLookupReply(_Wire):
    """Reply for a local `DesktopCallerLookupRequest` over `desktop-peer.sock`."""

    caller_alias: Annotated[int, Field(ge=0)] | None = None
    caller_label: Annotated[str, Field(max_length=256)] | None = None


class DesktopPeerReply(_Wire):
    """Reply returned across both `/peer/desktop-mcp` and local `desktop-peer.sock`."""

    ok: bool
    result: dict[str, object] | None = None
    error: str | None = None
    artifact_file: DesktopFilePayload | None = None
    artifact_remote_path: str | None = None
    artifact_stamp: str | None = None

    @model_validator(mode="after")
    def _validate_shape(self) -> Self:
        if self.ok:
            if self.result is None or self.error is not None:
                raise ValueError("ok=True requires result and forbids error")
            if self.artifact_file is None and (
                self.artifact_stamp is not None or self.artifact_remote_path is not None
            ):
                raise ValueError("artifact_stamp and artifact_remote_path require artifact_file")
            if (
                self.artifact_stamp is not None
                and _ARTIFACT_STAMP_RE.fullmatch(self.artifact_stamp) is None
            ):
                raise ValueError("artifact_stamp must match YYYYMMDDTHHMMSSffffff")
        elif (
            not self.error
            or self.result is not None
            or self.artifact_file is not None
            or self.artifact_remote_path is not None
            or self.artifact_stamp is not None
        ):
            raise ValueError("ok=False requires non-empty error and forbids result/artifact")
        return self
