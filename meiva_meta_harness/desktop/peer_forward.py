# meiva:note
# Client and cross-host file-transfer helpers used by `browser-mcp` and `computer-mcp`
# when forwarding a tool call with a remote `host` argument over local `desktop-peer.sock`.

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Protocol
from uuid import UUID

from base.api_contracts.host.desktop_mcp import (
    DESKTOP_MCP_CALLER_LOOKUP_LINE_LIMIT,
    DESKTOP_MCP_CALLER_LOOKUP_TIMEOUT_S,
    DESKTOP_MCP_LOCAL_TIMEOUT_S,
    DESKTOP_MCP_MAX_TRANSFER_BYTES,
    HOST_PARAM_NAME,
    DesktopCallerLookupReply,
    DesktopCallerLookupRequest,
    DesktopFilePayload,
    DesktopForwardRequest,
    DesktopPeerReply,
    decode_file_payload,
    encode_file_payload,
    validate_capture_target_path,
    validate_host_arg,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.desktop.mcp_socket_bridge import LINE_LIMIT

_SAVED_SCREENSHOT_RE = re.compile(r"^Saved screenshot to (.+)\.$", re.MULTILINE)
_FORMAT_EXTENSIONS: dict[str, str] = {
    "png": ".png",
    "jpeg": ".jpeg",
    "webp": ".webp",
}


class DesktopForwardError(RuntimeError):
    """Raised when a remote desktop MCP call cannot be forwarded or fails remotely."""


class DesktopPeerForwarder(Protocol):
    async def forward(self, request: DesktopForwardRequest) -> DesktopPeerReply: ...


class UnixDesktopPeerForwarder:
    """Dials the local Host's `desktop-peer.sock` for one remote desktop MCP call."""

    def __init__(
        self, socket_path: Path, *, timeout_s: float = DESKTOP_MCP_LOCAL_TIMEOUT_S
    ) -> None:
        self._socket_path = socket_path
        self._timeout_s = timeout_s

    async def forward(self, request: DesktopForwardRequest) -> DesktopPeerReply:
        try:
            reader, writer = await asyncio.open_unix_connection(
                path=str(self._socket_path), limit=LINE_LIMIT
            )
        except OSError as exc:
            raise DesktopForwardError(
                f"fleet peer forwarding is unavailable on this host ({self._socket_path}: {exc})"
            ) from exc
        try:
            line_out = (request.model_dump_json() + "\n").encode("utf-8")

            async def roundtrip() -> bytes:
                writer.write(line_out)
                await writer.drain()
                raw = await reader.readline()
                if not raw:
                    raise DesktopForwardError("fleet peer forwarder closed the connection")
                return raw

            raw_reply = await asyncio.wait_for(roundtrip(), timeout=self._timeout_s)
        except TimeoutError as exc:
            raise DesktopForwardError(
                f"host {request.target_host} is unreachable (local forwarder timed out after {self._timeout_s:g}s)"
            ) from exc
        except OSError as exc:
            raise DesktopForwardError(f"fleet peer forwarding failed on this host: {exc}") from exc
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
        try:
            reply = DesktopPeerReply.model_validate_json(raw_reply)
        except ValueError as exc:
            raise DesktopForwardError(f"invalid reply from fleet peer forwarder: {exc}") from exc
        if not reply.ok:
            raise DesktopForwardError(reply.error or "remote desktop tool call failed")
        return reply

    async def lookup_caller(self, agent_id: UUID) -> tuple[int | None, str | None]:
        """Best-effort local `desktop-peer.sock` metadata lookup; returns `(alias, label)` or `(None, None)`."""
        timeout_s = min(self._timeout_s, DESKTOP_MCP_CALLER_LOOKUP_TIMEOUT_S)
        line_out = (
            DesktopCallerLookupRequest(op="lookup_caller", agent_id=agent_id).model_dump_json()
            + "\n"
        ).encode("utf-8")
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(timeout_s):
                reader, writer = await asyncio.open_unix_connection(
                    path=str(self._socket_path), limit=DESKTOP_MCP_CALLER_LOOKUP_LINE_LIMIT
                )
                writer.write(line_out)
                await writer.drain()
                raw_reply = await reader.readline()
        except (OSError, TimeoutError, ValueError):
            return None, None
        finally:
            if writer is not None:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
        if not raw_reply:
            return None, None
        try:
            reply = DesktopCallerLookupReply.model_validate_json(raw_reply)
        except ValueError:
            return None, None
        return reply.caller_alias, reply.caller_label


def split_host_arg(
    args: Mapping[str, object], *, local_host: str | None
) -> tuple[str | None, dict[str, object]]:
    """Strip and validate `host`; return `(None, clean_args)` when omitted or targeting local."""
    if HOST_PARAM_NAME not in args:
        return None, dict(args)
    target = validate_host_arg(args[HOST_PARAM_NAME])
    clean = {k: v for k, v in args.items() if k != HOST_PARAM_NAME}
    if local_host is not None and target == local_host:
        return None, clean
    return target, clean


def require_no_nested_host(args: Mapping[str, object], *, source_host: str | None) -> None:
    """Reject any remote call that still carries `host`, preventing A -> B -> A loops."""
    if source_host is not None and HOST_PARAM_NAME in args:
        raise ValueError("nested 'host' forwarding is forbidden on a remote call")


def rewrite_text_blocks(
    result: Mapping[str, object], transform: Callable[[str], str]
) -> dict[str, object]:
    """Return a shallow copy of a `CallToolResult` dict with text blocks transformed."""
    content = result.get("content")
    if not is_object_list(content):
        return dict(result)
    rewritten: list[object] = []
    for block in content:
        if is_object_dict(block) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                rewritten.append({**block, "text": transform(text)})
                continue
        rewritten.append(block)
    return {**result, "content": rewritten}


def write_file_atomic(target: Path, data: bytes) -> None:
    """Atomically write bytes with owner-only permissions (`0600`)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            tmp_path.chmod(0o600)
            _ = handle.write(data)
        tmp_path.replace(target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _screenshot_extension(args: Mapping[str, object], requested: Path) -> str:
    fmt = args.get("format")
    if isinstance(fmt, str) and fmt in _FORMAT_EXTENSIONS:
        return _FORMAT_EXTENSIONS[fmt]
    suffix = requested.suffix.lower()
    if suffix in {".png", ".jpeg", ".webp"}:
        return suffix
    if suffix == ".jpg":
        return ".jpeg"
    return ".png"


def prepare_chrome_upload(
    args: Mapping[str, object],
) -> tuple[dict[str, object], DesktopFilePayload, str]:
    """Validate and encode `chrome.upload_file`'s local `filePath`, stripping it from `args`."""
    raw_path = args.get("filePath")
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError("upload_file requires a non-empty 'filePath' string")
    local_path = Path(raw_path).expanduser()
    try:
        st = local_path.stat()
    except OSError as exc:
        raise ValueError(f"upload_file path is unreadable: {raw_path} ({exc})") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"upload_file path must be a regular file: {raw_path}")
    if st.st_size > DESKTOP_MCP_MAX_TRANSFER_BYTES:
        raise ValueError(
            f"upload_file {raw_path!r} ({st.st_size} bytes) exceeds the "
            f"{DESKTOP_MCP_MAX_TRANSFER_BYTES} byte transfer limit"
        )
    data = local_path.read_bytes()
    payload = encode_file_payload(local_path.name, data)
    clean_args = {k: v for k, v in args.items() if k != "filePath"}
    return clean_args, payload, raw_path


def map_capture_target_path(raw_path: str, *, caller_home: Path | None) -> tuple[str, Path]:
    """Return `(portable_target_path, local_destination)` for `chrome.take_screenshot`."""
    if raw_path.startswith("~/"):
        if caller_home is None:
            raise ValueError("cannot expand '~/' screenshot path without caller home")
        portable = validate_capture_target_path(raw_path)
        local_dest = caller_home / portable[2:]
        return portable, local_dest
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise ValueError("remote take_screenshot filePath must be an absolute path or '~/...'")
    if caller_home is not None:
        resolved_home = caller_home.expanduser().resolve()
        resolved_candidate = candidate.resolve()
        if resolved_candidate.is_relative_to(resolved_home):
            rel = resolved_candidate.relative_to(resolved_home)
            if rel.parts:
                return validate_capture_target_path("~/" + rel.as_posix()), candidate
    return validate_capture_target_path(candidate.as_posix()), candidate


def prepare_chrome_screenshot_capture(
    args: Mapping[str, object],
    *,
    caller_home: Path | None = None,
) -> tuple[dict[str, object], str | None, str | None, Path | None]:
    """Strip `filePath` from `chrome.take_screenshot` args and return `(args, ext, target_path, local_dest)`."""
    if "filePath" not in args or args["filePath"] is None:
        return dict(args), None, None, None
    raw_path = args["filePath"]
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError("take_screenshot filePath must be a non-empty string")
    capture_target_path, target = map_capture_target_path(raw_path, caller_home=caller_home)
    if target.exists() and target.is_dir():
        raise ValueError(f"take_screenshot filePath is a directory: {raw_path}")
    ext = _screenshot_extension(args, target)
    clean_args = {k: v for k, v in args.items() if k != "filePath"}
    return clean_args, ext, capture_target_path, target


def finish_chrome_upload_result(
    result: Mapping[str, object], *, upload_name: str, local_path: str
) -> dict[str, object]:
    """Rewrite the target host's upload placeholder back to the caller's local path."""
    placeholder = f"<upload:{upload_name}>"
    return rewrite_text_blocks(result, lambda text: text.replace(placeholder, local_path))


def finish_chrome_screenshot_result(
    result: Mapping[str, object],
    artifact: DesktopFilePayload | None,
    *,
    requested_path: Path | None,
    remote_path: str | None = None,
    fallback_path: Path | None = None,
) -> dict[str, object]:
    """Save a transferred screenshot artifact locally and rewrite `Saved screenshot to ...`."""
    if artifact is None:
        if requested_path is not None and result.get("isError") is not True:
            raise DesktopForwardError("remote take_screenshot returned no screenshot file")
        return dict(result)
    data = decode_file_payload(artifact)
    if requested_path is not None:
        destination = requested_path
    elif fallback_path is not None:
        suffix = Path(artifact.name).suffix or ".png"
        destination = fallback_path.with_suffix(suffix)
    else:
        raise DesktopForwardError("remote take_screenshot returned a file with no destination")
    write_file_atomic(destination, data)

    placeholder = f"<screenshot:{artifact.name}>"

    def _rewrite(text: str) -> str:
        if placeholder in text:
            updated = text.replace(placeholder, str(destination))
        elif _SAVED_SCREENSHOT_RE.search(text) is not None:
            updated = _SAVED_SCREENSHOT_RE.sub(
                lambda _m: f"Saved screenshot to {destination}.", text
            )
        else:
            return text
        if remote_path is not None:
            return f"{updated}\nRemote copy saved to {remote_path}."
        return updated

    return rewrite_text_blocks(result, _rewrite)


def finish_computer_snapshot_result(
    result: Mapping[str, object],
    artifact: DesktopFilePayload | None,
    *,
    local_path: Path,
    remote_path: str | None = None,
) -> dict[str, object]:
    """Save a remote `computer.snapshot` PNG to `local_path` and preserve `remote_path`."""
    if artifact is None:
        return dict(result)
    data = decode_file_payload(artifact)
    write_file_atomic(local_path, data)

    def _rewrite(text: str) -> str:
        try:
            parsed = object_of(json.loads, text)
        except ValueError:
            return text
        if not is_object_dict(parsed) or "path" not in parsed:
            return text
        updated = {**parsed, "path": str(local_path)}
        if remote_path is not None:
            updated["remote_path"] = remote_path
        return json.dumps(updated, ensure_ascii=False)

    return rewrite_text_blocks(result, _rewrite)
