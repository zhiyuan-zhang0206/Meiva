# meiva:note
# Authenticated cross-host desktop MCP relay: serves the local owner-only `desktop-peer.sock`
# forwarder door and the `:18282` `/peer/desktop-mcp` route over `AgentMessagePeerExchange`.

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import shutil
import stat
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from base.api_contracts.host.desktop_mcp import (
    DESKTOP_MCP_CALLER_LOOKUP_LINE_LIMIT,
    DESKTOP_MCP_CALLER_LOOKUP_TIMEOUT_S,
    DESKTOP_MCP_MAX_TRANSFER_BYTES,
    DESKTOP_MCP_PEER_BODY_LIMIT,
    DESKTOP_MCP_PEER_PATH,
    DESKTOP_MCP_PEER_TIMEOUT_S,
    DESKTOP_MCP_SIDECAR_TIMEOUT_S,
    DESKTOP_MCP_STAGE_DIR_NAME,
    SNAPSHOT_TOOLS,
    DesktopCallerLookupReply,
    DesktopCallerLookupRequest,
    DesktopFilePayload,
    DesktopForwardRequest,
    DesktopMcpService,
    DesktopPeerReply,
    DesktopPeerRequest,
    decode_file_payload,
    encode_file_payload,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.paths import (
    chrome_mcp_socket_candidates,
    computer_mcp_socket,
    ensure_mcp_socket_parent,
    logs_path,
    mcp_socket_fallback_dir,
    run_dir,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_owner
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.host.net.peer_exchange import (
    PeerErrorReply,
    PeerHTTPStatusError,
    PeerRefusedError,
    PeerTimeoutError,
    PeerUnconfirmedError,
    PeerUnreachableError,
)

_JSON = "application/json"
_SOCKET_LINE_LIMIT = 64 * 1024 * 1024
_SAVED_SCREENSHOT_RE = re.compile(r"^Saved screenshot to (.+)\.$", re.MULTILINE)
_SNAPSHOT_STAMP_RE = re.compile(r"^agent-(?:[0-9a-f-]+|none)-(\d{8}T\d{12})\.png$")
_log = logging.getLogger(__name__)
CallerLookup = Callable[[UUID], tuple[str | None, int | None]]
_MAX_CALLER_LABEL_LEN = 256


def _http_error(status: int, message: str) -> tuple[int, bytes, str]:
    return status, PeerErrorReply(error=message).model_dump_json().encode("utf-8"), _JSON


def _rewrite_text_blocks(
    result: Mapping[str, object], transform: Callable[[str], str]
) -> dict[str, object]:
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


def _read_regular_file_capped(path: Path) -> bytes:
    try:
        st = path.stat()
    except OSError as exc:
        raise ValueError(f"artifact file {path.name!r} is unreadable: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"artifact file {path.name!r} is not a regular file")
    if st.st_size > DESKTOP_MCP_MAX_TRANSFER_BYTES:
        raise ValueError(
            f"artifact file {path.name!r} ({st.st_size} bytes) exceeds the "
            f"{DESKTOP_MCP_MAX_TRANSFER_BYTES} byte transfer limit"
        )
    return path.read_bytes()


def _extract_snapshot_path(result: Mapping[str, object]) -> Path | None:
    content = result.get("content")
    if not is_object_list(content):
        return None
    for block in content:
        if not is_object_dict(block) or block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        try:
            parsed = object_of(json.loads, text)
        except ValueError:
            continue
        if (
            is_object_dict(parsed)
            and isinstance((raw_path := parsed.get("path")), str)
            and raw_path
        ):
            return Path(raw_path)
    return None


def _extract_saved_screenshot_path(result: Mapping[str, object]) -> Path | None:
    content = result.get("content")
    if not is_object_list(content):
        return None
    for block in content:
        if not is_object_dict(block) or block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        match = _SAVED_SCREENSHOT_RE.search(text)
        if match is not None:
            return Path(match.group(1))
    return None


def _is_within_dir(candidate: Path, root: Path) -> bool:
    try:
        resolved_candidate = candidate.resolve(strict=True)
        resolved_root = root.resolve(strict=True)
    except OSError:
        return False
    return resolved_candidate.is_relative_to(resolved_root)


def _collect_snapshot_artifact(
    home: Path, result: Mapping[str, object]
) -> tuple[DesktopFilePayload | None, str | None, str | None]:
    # A failed batch still carries the capture it took. A failed snapshot names no path.
    remote_path = _extract_snapshot_path(result)
    if remote_path is None:
        return None, None, None
    snapshots_root = logs_path(home) / "computer" / "snapshots"
    if not _is_within_dir(remote_path, snapshots_root):
        raise ValueError("snapshot path escaped the local snapshots directory")
    resolved = remote_path.resolve(strict=True)
    # Keep the target host's snapshot persistently (dual-side save).
    data = _read_regular_file_capped(resolved)
    stamp_match = _SNAPSHOT_STAMP_RE.fullmatch(resolved.name)
    stamp = stamp_match.group(1) if stamp_match is not None else None
    return encode_file_payload(resolved.name, data), str(resolved), stamp


def _untransferred_snapshot(result: Mapping[str, object], error: str) -> dict[str, object]:
    """The reply of a tool that saved a capture which stays on this host."""

    def rewrite(text: str) -> str:
        parsed = object_of(json.loads, text)
        if not is_object_dict(parsed) or "path" not in parsed:
            return text
        body = {"remote_path" if key == "path" else key: value for key, value in parsed.items()}
        return json.dumps({**body, "snapshot_error": error}, ensure_ascii=False)

    return _rewrite_text_blocks(result, rewrite)


def _matches_target_screenshot_path(
    resolved: Path, target_path: str, *, target_home: Path | None
) -> bool:
    if target_path.startswith("~/"):
        if target_home is None:
            return False
        resolved_home = target_home.resolve()
        rel = target_path[2:]
        try:
            expected = (resolved_home / rel).resolve()
        except OSError:
            return False
        if not expected.is_relative_to(resolved_home):
            return False
        return resolved.is_relative_to(resolved_home) and (
            resolved == expected or resolved.with_suffix("") == expected
        )
    target = Path(target_path)
    try:
        resolved_target = target.resolve()
    except OSError:
        resolved_target = target
    return resolved == resolved_target or resolved.with_suffix("") == resolved_target


def _collect_screenshot_artifact(
    home: Path,
    result: Mapping[str, object],
    *,
    target_home: Path | None,
    capture_target_path: str | None,
) -> tuple[DesktopFilePayload | None, str | None]:
    if result.get("isError") is True:
        return None, None
    candidate = _extract_saved_screenshot_path(result)
    if candidate is None:
        return None, None
    persistent_root = logs_path(home) / "browser" / "screenshots"
    allowed = _is_within_dir(candidate, persistent_root)
    if not allowed and capture_target_path is not None:
        try:
            resolved_check = candidate.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"saved screenshot file is unreadable: {candidate} ({exc})") from exc
        allowed = _matches_target_screenshot_path(
            resolved_check, capture_target_path, target_home=target_home
        )
    if not allowed:
        raise ValueError("screenshot path escaped allowed persistent screenshot locations")
    resolved = candidate.resolve(strict=True)
    # Keep the target host's screenshot persistently (dual-side save).
    data = _read_regular_file_capped(resolved)
    return encode_file_payload(resolved.name, data), str(resolved)


def _allocate_stage_dir(stage_root: Path, seq_iter: itertools.count[int], prefix: str) -> Path:
    stage_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    while True:
        candidate = stage_root / f"{prefix}-{next(seq_iter)}"
        try:
            candidate.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            continue
        return candidate


async def _call_local_sidecar(
    socket_path: Path,
    payload: Mapping[str, object],
    *,
    service: DesktopMcpService,
    timeout_s: float,
) -> tuple[bool, dict[str, object] | None, str | None]:
    try:
        reader, writer = await asyncio.open_unix_connection(
            path=str(socket_path), limit=_SOCKET_LINE_LIMIT
        )
    except OSError as exc:
        return False, None, f"{service} MCP daemon is unavailable on this host ({exc})"
    try:
        encoded = (json.dumps({"id": 1, **payload}, ensure_ascii=False) + "\n").encode("utf-8")

        async def roundtrip() -> bytes:
            writer.write(encoded)
            await writer.drain()
            raw = await reader.readline()
            if not raw:
                raise ConnectionError(f"{service} MCP daemon closed the connection")
            return raw

        line = await asyncio.wait_for(roundtrip(), timeout=timeout_s)
    except TimeoutError:
        return False, None, f"{service} MCP daemon timed out after {timeout_s:g}s"
    except OSError as exc:
        return False, None, f"{service} MCP daemon failed: {exc}"
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    try:
        resp = object_of(json.loads, line)
    except ValueError as exc:
        return False, None, f"{service} MCP daemon returned invalid JSON: {exc}"
    if not is_object_dict(resp):
        return False, None, f"{service} MCP daemon returned a non-object response"
    if resp.get("ok") is not True:
        return False, None, str(resp.get("error") or f"{service} MCP daemon error")
    result = resp.get("result")
    if not is_object_dict(result):
        return False, None, f"{service} MCP daemon returned a non-object tool result"
    return True, result, None


def _stage_upload_file(
    req: DesktopPeerRequest, upload_dir: Path | None
) -> tuple[dict[str, object], Path | None]:
    args = dict(req.args)
    if req.upload_file is None or upload_dir is None:
        return args, None
    staged_path = upload_dir / req.upload_file.name
    _ = staged_path.write_bytes(decode_file_payload(req.upload_file))
    staged_path.chmod(0o600)
    args["filePath"] = str(staged_path)
    return args, staged_path


def _mask_staged_text(text: str, staged_path: Path, upload_name: str) -> str:
    placeholder = f"<upload:{upload_name}>"
    return text.replace(str(staged_path), placeholder).replace(
        str(staged_path.resolve()), placeholder
    )


def _sidecar_request_payload(req: DesktopPeerRequest, args: dict[str, object]) -> dict[str, object]:
    payload: dict[str, object] = {
        "method": "call_tool",
        "tool": req.tool,
        "args": args,
        "source_host": req.source_host,
    }
    if req.service == "chrome":
        if req.agent_id is not None:
            payload["agent_id"] = str(req.agent_id)
        if req.capture_target_path is not None:
            payload["capture_target_path"] = req.capture_target_path
        if req.capture_file_ext is not None:
            payload["capture_file_ext"] = req.capture_file_ext
    else:
        payload["agent_id"] = None if req.agent_id is None else str(req.agent_id)
    if req.caller_alias is not None:
        payload["caller_alias"] = req.caller_alias
    if req.caller_label is not None:
        payload["caller_label"] = req.caller_label
    return payload


async def _resolve_caller_metadata(
    agent_id: UUID | None,
    lookup: CallerLookup | None,
) -> tuple[int | None, str | None]:
    if agent_id is None or lookup is None:
        return None, None
    try:
        raw_label, raw_alias = await asyncio.to_thread(lookup, agent_id)
    except Exception as exc:
        _log.warning("Could not resolve caller display metadata for %s: %s", agent_id, exc)
        return None, None
    alias = (
        raw_alias
        if isinstance(raw_alias, int) and not isinstance(raw_alias, bool) and raw_alias >= 0
        else None
    )
    label = raw_label[:_MAX_CALLER_LABEL_LEN] if isinstance(raw_label, str) and raw_label else None
    return alias, label


def _collect_reply_artifact(
    home: Path,
    req: DesktopPeerRequest,
    result: Mapping[str, object],
    *,
    target_home: Path | None,
) -> tuple[DesktopFilePayload | None, str | None, str | None]:
    if req.service == "computer" and req.tool in SNAPSHOT_TOOLS:
        return _collect_snapshot_artifact(home, result)
    if req.service == "chrome" and req.tool == "take_screenshot":
        artifact, remote_path = _collect_screenshot_artifact(
            home,
            result,
            target_home=target_home,
            capture_target_path=req.capture_target_path,
        )
        return artifact, remote_path, None
    return None, None, None


class DesktopMcpPeer:
    """Owns both sides of cross-host desktop MCP forwarding for one Host."""

    def __init__(
        self,
        *,
        local_host: str,
        known_hosts: frozenset[str],
        peer_hosts: frozenset[str],
        exchange: AgentMessagePeerExchange,
        home: Path,
        user_home_dir: Path | None = None,
        timeout_s: float = DESKTOP_MCP_PEER_TIMEOUT_S,
        sidecar_timeout_s: float = DESKTOP_MCP_SIDECAR_TIMEOUT_S,
        chrome_socket: Path | None = None,
        computer_socket: Path | None = None,
        caller_lookup: CallerLookup | None = None,
    ) -> None:
        self._local_host = local_host
        self._known_hosts = known_hosts
        self._peer_hosts = peer_hosts - {local_host}
        self._exchange = exchange
        self._home = home
        self._user_home_dir = user_home_dir
        self._timeout_s = timeout_s
        self._sidecar_timeout_s = sidecar_timeout_s
        self._chrome_socket = chrome_socket
        self._computer_socket = computer_socket
        self._caller_lookup = caller_lookup
        self._stage_seq = itertools.count(1)

    def _resolve_socket(self, service: DesktopMcpService) -> Path:
        if service == "chrome":
            if self._chrome_socket is not None:
                return self._chrome_socket
            matches = chrome_mcp_socket_candidates(self._home)
            if not matches:
                raise FileNotFoundError(
                    f"chrome MCP daemon is not running on host {self._local_host}"
                )
            return matches[0]
        if self._computer_socket is not None:
            return self._computer_socket
        return computer_mcp_socket(self._home)

    async def lookup_caller(
        self, agent_id: UUID, *, caller_lookup: CallerLookup | None = None
    ) -> DesktopCallerLookupReply:
        """Resolve local caller display metadata on `desktop-peer.sock` (soft-degrades to nulls)."""
        try:
            alias, label = await asyncio.wait_for(
                _resolve_caller_metadata(
                    agent_id,
                    caller_lookup if caller_lookup is not None else self._caller_lookup,
                ),
                timeout=DESKTOP_MCP_CALLER_LOOKUP_TIMEOUT_S,
            )
        except TimeoutError:
            _log.warning("Caller display metadata lookup timed out for %s", agent_id)
            return DesktopCallerLookupReply()
        return DesktopCallerLookupReply(caller_alias=alias, caller_label=label)

    async def forward_local(
        self, raw: bytes, *, caller_lookup: CallerLookup | None = None
    ) -> DesktopPeerReply:
        """Handle one local `desktop-peer.sock` request from a sidecar on this Host."""
        try:
            request = DesktopForwardRequest.model_validate_json(raw)
        except ValueError as exc:
            return DesktopPeerReply(ok=False, error=f"invalid desktop forward request: {exc}")
        target = request.target_host
        if target == self._local_host:
            return DesktopPeerReply(
                ok=False,
                error=f"target host {target!r} is the local host and must execute locally",
            )
        if target not in self._peer_hosts:
            available = ", ".join(sorted(self._peer_hosts)) or "none"
            return DesktopPeerReply(
                ok=False,
                error=f"unknown host {target} (available: {available})",
            )
        alias, label = await _resolve_caller_metadata(
            request.agent_id,
            caller_lookup if caller_lookup is not None else self._caller_lookup,
        )
        peer_req = DesktopPeerRequest(
            source_host=self._local_host,
            target_host=target,
            service=request.service,
            tool=request.tool,
            args=request.args,
            agent_id=request.agent_id,
            caller_alias=alias,
            caller_label=label,
            upload_file=request.upload_file,
            capture_file_ext=request.capture_file_ext,
            capture_target_path=request.capture_target_path,
        )
        try:
            reply_bytes = await ask_owner(
                self._exchange,
                target,
                DESKTOP_MCP_PEER_PATH,
                peer_req.model_dump_json().encode("utf-8"),
                limit=DESKTOP_MCP_PEER_BODY_LIMIT,
                timeout=self._timeout_s,
            )
        except PeerUnreachableError as exc:
            return DesktopPeerReply(ok=False, error=f"host {target} is unreachable: {exc}")
        except PeerRefusedError as exc:
            return DesktopPeerReply(
                ok=False,
                error=f"host {target} refused desktop MCP call: {exc.reason or exc}",
            )
        except PeerUnconfirmedError as exc:
            return DesktopPeerReply(
                ok=False,
                error=f"host {target} {self._no_result(exc.error)}; the call may have run there",
            )
        try:
            return DesktopPeerReply.model_validate_json(reply_bytes)
        except ValueError as exc:
            return DesktopPeerReply(
                ok=False,
                error=f"invalid desktop MCP reply from host {target}: {exc}",
            )

    def _no_result(self, error: Exception) -> str:
        """What became of a call that reached the peer and has no result."""
        if isinstance(error, (PeerTimeoutError, TimeoutError)):
            return f"timed out after {self._timeout_s:g}s"
        if isinstance(error, PeerHTTPStatusError):
            return f"failed: {error.reason or error}"
        return f"gave no answer ({error})"

    def _admit(self, req: DesktopPeerRequest) -> bool:
        return (
            req.target_host == self._local_host
            and req.source_host != self._local_host
            and req.source_host in self._known_hosts
        )

    async def _execute_remote(self, req: DesktopPeerRequest) -> DesktopPeerReply:
        try:
            socket_path = self._resolve_socket(req.service)
        except FileNotFoundError as exc:
            return DesktopPeerReply(ok=False, error=str(exc))

        stage_root = run_dir(self._home) / DESKTOP_MCP_STAGE_DIR_NAME
        upload_dir = (
            None
            if req.upload_file is None
            else _allocate_stage_dir(stage_root, self._stage_seq, "upload")
        )
        try:
            args, staged_path = await asyncio.to_thread(_stage_upload_file, req, upload_dir)
            ok, result, err = await _call_local_sidecar(
                socket_path,
                _sidecar_request_payload(req, args),
                service=req.service,
                timeout_s=self._sidecar_timeout_s,
            )
            upload_name = None if req.upload_file is None else req.upload_file.name
            if not ok or result is None:
                message = err or f"{req.service} MCP daemon error"
                if staged_path is not None and upload_name is not None:
                    message = _mask_staged_text(message, staged_path, upload_name)
                return DesktopPeerReply(ok=False, error=message)
            if staged_path is not None and upload_name is not None:
                result = _rewrite_text_blocks(
                    result, lambda text: _mask_staged_text(text, staged_path, upload_name)
                )
            try:
                artifact, remote_path, stamp = await asyncio.to_thread(
                    _collect_reply_artifact,
                    self._home,
                    req,
                    result,
                    target_home=self._user_home_dir,
                )
            except ValueError as exc:
                if req.tool != "batch":
                    return DesktopPeerReply(ok=False, error=str(exc))
                # The steps already ran: a bare error would invite the caller to repeat them.
                result = _untransferred_snapshot(result, str(exc))
                return DesktopPeerReply(ok=True, result=result)
            return DesktopPeerReply(
                ok=True,
                result=result,
                artifact_file=artifact,
                artifact_remote_path=remote_path,
                artifact_stamp=stamp,
            )
        finally:
            if upload_dir is not None:
                shutil.rmtree(upload_dir, ignore_errors=True)

    def route(self) -> PeerRoute:
        """Authenticated `:18282` route accepting forwarded desktop MCP calls from known peers."""

        async def receive(raw: bytes) -> tuple[int, bytes, str]:
            try:
                req = DesktopPeerRequest.model_validate_json(raw)
            except ValueError as exc:
                return _http_error(400, f"invalid desktop MCP peer request: {exc}")
            if not self._admit(req):
                return _http_error(403, "desktop MCP peer request sender or target is not admitted")
            try:
                reply = await self._execute_remote(req)
            except Exception as exc:
                _log.exception(
                    "Desktop MCP peer call %s.%s from %s failed",
                    req.service,
                    req.tool,
                    req.source_host,
                )
                return _http_error(500, f"desktop MCP execution failed: {exc}")
            body = reply.model_dump_json().encode("utf-8")
            if len(body) > DESKTOP_MCP_PEER_BODY_LIMIT:
                # The tool already ran, and a 413 would say that this Host took nothing.
                large = DesktopPeerReply(
                    ok=False,
                    error=f"the call ran on {self._local_host}, but its reply is over the "
                    f"{DESKTOP_MCP_PEER_BODY_LIMIT} byte limit",
                )
                body = large.model_dump_json().encode("utf-8")
            return 200, body, _JSON

        return PeerRoute(DESKTOP_MCP_PEER_PATH, receive, DESKTOP_MCP_PEER_BODY_LIMIT)


async def _dispatch_local_line(
    peer: DesktopMcpPeer,
    line: bytes,
    caller_lookup: CallerLookup | None,
) -> bytes:
    parsed: object = None
    if len(line) <= DESKTOP_MCP_CALLER_LOOKUP_LINE_LIMIT:
        with suppress(ValueError):
            parsed = object_of(json.loads, line)
    if is_object_dict(parsed) and parsed.get("op") == "lookup_caller":
        try:
            lookup_req = DesktopCallerLookupRequest.model_validate_json(line)
        except ValueError as exc:
            _log.warning("Invalid local caller lookup request: %s", exc)
            return DesktopCallerLookupReply().model_dump_json().encode("utf-8")
        lookup_reply = await peer.lookup_caller(lookup_req.agent_id, caller_lookup=caller_lookup)
        return lookup_reply.model_dump_json().encode("utf-8")
    reply = await peer.forward_local(line, caller_lookup=caller_lookup)
    return reply.model_dump_json().encode("utf-8")


async def _handle_local_client(
    peer: DesktopMcpPeer,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    caller_lookup: CallerLookup | None,
) -> None:
    try:
        with suppress(ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            line = await reader.readline()
            if not line:
                return
            payload = await _dispatch_local_line(peer, line, caller_lookup)
            writer.write(payload + b"\n")
            await writer.drain()
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def serve_desktop_peer(
    path: Path,
    peer: DesktopMcpPeer,
    stop: asyncio.Event,
    ready: Callable[[], None],
    *,
    euid: int,
    caller_lookup: CallerLookup | None = None,
) -> None:
    """Serve the owner-only (`0600`) local `desktop-peer.sock` listener until `stop`."""
    if path.parent == mcp_socket_fallback_dir():
        _ = ensure_mcp_socket_parent(path)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != euid:
            raise ValueError("desktop-peer socket path already names an unrelated file")
        path.unlink()
    server = await asyncio.start_unix_server(
        lambda r, w: _handle_local_client(peer, r, w, caller_lookup),
        path=str(path),
        start_serving=False,
        limit=_SOCKET_LINE_LIMIT,
    )
    identity = path.lstat()
    try:
        async with server:
            path.chmod(0o600)
            await server.start_serving()
            ready()
            _ = await stop.wait()
    finally:
        with suppress(FileNotFoundError):
            if os.path.samestat(identity, path.lstat()):
                path.unlink()
