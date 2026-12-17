# meiva:note
# Codex app-server JSON-RPC runner that reads rate limit windows.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

import contextlib
import json
import os
import selectors
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypeGuard

from base.host.boundary.untyped import object_of
from meiva_builtins.plugins.meiva_usage.parsers import sanitize_codex_rpc_error
from meiva_builtins.plugins.meiva_usage.types import UsageProbeError


def _is_mapping(val: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(val, Mapping)


CodexRpcRunner = Callable[[Path, Mapping[str, str], float], Mapping[str, object]]


def find_codex_binary(
    environ: Mapping[str, str],
    *,
    user_home: Path | None = None,
) -> str | None:
    path_val = environ.get("PATH", "")
    for segment in path_val.split(":"):
        trimmed = segment.strip()
        if not trimmed:
            continue
        candidate = Path(trimmed) / "codex"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    fallback_candidates: list[Path] = []
    if user_home is not None:
        fallback_candidates.append(user_home / ".local" / "bin" / "codex")
    fallback_candidates.append(Path("/opt/homebrew/bin/codex"))

    for candidate in fallback_candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    return None


def _parse_json_object(line: str) -> Mapping[str, object] | None:
    try:
        raw = object_of(json.loads, line)
    except (json.JSONDecodeError, ValueError):
        return None
    return raw if _is_mapping(raw) else None


def _read_next_rpc_message(
    proc: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    deadline: float,
    pending: list[bytes],
) -> Mapping[str, object]:
    while True:
        buf = pending[0]
        if b"\n" in buf:
            line_bytes, rest = buf.split(b"\n", 1)
            pending[0] = rest
            line = line_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            parsed = _parse_json_object(line)
            if parsed is not None:
                return parsed
            continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UsageProbeError("codex app-server timed out")

        events = selector.select(timeout=max(0.0, remaining))
        if not events:
            raise UsageProbeError("codex app-server timed out")

        if proc.stdout is None:
            raise UsageProbeError("codex app-server stdout closed")
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            raise UsageProbeError("codex app-server exited before response")
        pending[0] = buf + chunk


def _communicate_codex_rpc(
    proc: subprocess.Popen[bytes],
    timeout_s: float = 10.0,
) -> Mapping[str, object]:
    if proc.stdin is None or proc.stdout is None:
        raise UsageProbeError("Failed to open stdio pipes for codex app-server")

    deadline = time.monotonic() + timeout_s
    pending: list[bytes] = [b""]

    with selectors.DefaultSelector() as selector:
        _ = selector.register(proc.stdout, selectors.EVENT_READ)

        init_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "meiva-usage", "version": "1.0"}},
            }
        )
        try:
            _ = proc.stdin.write((init_req + "\n").encode("utf-8"))
            proc.stdin.flush()
        except OSError as exc:
            raise UsageProbeError(f"Failed to write to codex app-server: {exc}") from exc

        while True:
            msg = _read_next_rpc_message(proc, selector, deadline, pending)
            if msg.get("id") == 1:
                if "error" in msg:
                    clean_msg = sanitize_codex_rpc_error(msg["error"])
                    raise UsageProbeError(clean_msg)
                break

        read_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/rateLimits/read",
                "params": None,
            }
        )
        try:
            _ = proc.stdin.write((read_req + "\n").encode("utf-8"))
            proc.stdin.flush()
        except OSError as exc:
            raise UsageProbeError(f"Failed to write to codex app-server: {exc}") from exc

        while True:
            msg = _read_next_rpc_message(proc, selector, deadline, pending)
            if msg.get("id") == 2:
                if "error" in msg:
                    clean_msg = sanitize_codex_rpc_error(msg["error"])
                    raise UsageProbeError(clean_msg)
                if "result" not in msg:
                    raise UsageProbeError("codex app-server returned no result")
                raw_result = msg["result"]
                if not _is_mapping(raw_result):
                    raise UsageProbeError("codex app-server returned non-object result")
                return raw_result


# meiva:note
# Execute initialize and rateLimits read over JSON-RPC with codex app-server.
# Fixed argv runs the local codex app-server child process.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md
def default_codex_rpc_runner(
    home: Path,
    environ: Mapping[str, str],
    timeout_s: float = 10.0,
    *,
    user_home: Path | None = None,
    binary_finder: Callable[..., str | None] | None = None,
    pinned_executable: Path | None = None,
) -> Mapping[str, object]:
    if pinned_executable is None:
        finder = binary_finder or find_codex_binary
        effective_home = (
            user_home
            if user_home is not None
            else (home.parent if home.name.startswith(".codex") else None)
        )
        try:
            codex_bin = finder(environ, user_home=effective_home)
        except TypeError:
            codex_bin = finder(environ)
    else:
        codex_bin = str(pinned_executable)
    if not codex_bin:
        raise UsageProbeError("codex binary not found in PATH")

    env = dict(environ)
    env["CODEX_HOME"] = str(home)
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(  # noqa: S603
            [codex_bin, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        return _communicate_codex_rpc(proc, timeout_s=timeout_s)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UsageProbeError(f"Codex RPC runner failed: {exc}") from exc
    finally:
        if proc is not None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
                _ = proc.wait(timeout=2.0)
