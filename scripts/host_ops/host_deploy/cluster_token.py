"""The cluster peer token and the host.json change the cutover makes for it.

Every peer listener admits a request only with `Authorization: Bearer <cluster token>`, the same
random value on every Node. The cutover reuses the token the targets already hold (so a retry or a
partial run never splits the cluster), mints one when none holds it, and refuses when two targets
disagree. The value travels to a target on the shell's stdin, lands in a mode 0600 file inside the
host home, and is never printed, logged or put in a report.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Final, Protocol

from pydantic import JsonValue, TypeAdapter

TOKEN_FILE_NAME: Final[str] = "cluster-peer.token"  # noqa: S105 -- a file name, not a secret
# Signed per-Agent / per-schedule grants retired by the cluster-token cutover (#9921, #9925).
RETIRED_CONFIG_KEYS: Final[tuple[str, ...]] = (
    "operator_peer_grants",
    "machine_schedule_peer_grants",
)
_OBJECT: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])
_TOKEN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{32,256}")


class Shell(Protocol):
    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]: ...


@dataclass(frozen=True, slots=True)
class HostConfigPlan:
    """What the cutover changes in one host's startup config; `rendered` is None when nothing."""

    name: str
    sha256: str
    token_path: str | None
    changes: tuple[str, ...]
    rendered: bytes | None = field(repr=False)

    def report(self) -> dict[str, object]:
        return {
            "file": self.name,
            "changes": list(self.changes),
            "cluster_token_file": self.token_path,
        }


def plan_host_config(name: str, raw: bytes, host_home: str) -> HostConfigPlan:
    """Drop the retired grant keys and point `peer.cluster_token_file` into the host home."""
    try:
        doc = _OBJECT.validate_json(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a JSON object") from error
    changes = [f"remove {key}" for key in RETIRED_CONFIG_KEYS if key in doc]
    for key in RETIRED_CONFIG_KEYS:
        _ = doc.pop(key, None)
    peer = doc.get("peer")
    token_path: str | None = None
    if isinstance(peer, dict):
        current = peer.get("cluster_token_file")
        if isinstance(current, str):
            token_path = current
        else:
            token_path = f"{host_home.rstrip('/')}/{TOKEN_FILE_NAME}"
            peer["cluster_token_file"] = token_path
            changes.append("set peer.cluster_token_file")
    rendered = (json.dumps(doc, indent=2) + "\n").encode() if changes else None
    return HostConfigPlan(
        name, hashlib.sha256(raw).hexdigest(), token_path, tuple(changes), rendered
    )


def read_held_token(shell: Shell, path: str) -> str | None:
    """The token a target already holds at `path`, or None when it holds no valid one."""
    rc, out = shell.sh(f"cat {shlex.quote(path)} 2>/dev/null")
    token = out.decode("ascii", errors="replace").strip() if rc == 0 else ""
    return token if _TOKEN.fullmatch(token) else None


def choose_cluster_token(held: Iterable[str | None], mint: Callable[[], str]) -> str:
    """The one token every target must hold: the one already held, else a freshly minted one."""
    distinct = {token for token in held if token is not None}
    if len(distinct) > 1:
        raise RuntimeError(
            "targets hold different cluster tokens; nothing was changed. Remove the stray "
            f"{TOKEN_FILE_NAME} files by hand so that one token remains, then retry"
        )
    token = distinct.pop() if distinct else mint()
    if _TOKEN.fullmatch(token) is None:
        raise RuntimeError("minted cluster token does not match the host token format")
    return token


def write_private(shell: Shell, path: str, data: bytes) -> None:
    """Atomically write `data` (sent on stdin, never on the command line) with mode 0600."""
    q = shlex.quote(path)
    tmp = shlex.quote(f"{path}.new")
    script = (
        f'umask 077 && mkdir -p "$(dirname {q})" && cat > {tmp} && chmod 600 {tmp} '
        f"&& mv -f {tmp} {q}"
    )
    rc, _ = shell.sh(script, data)
    if rc != 0:
        raise RuntimeError(f"private write failed: {path}")
