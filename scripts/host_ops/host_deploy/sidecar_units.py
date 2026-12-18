"""The launch arguments of a managed desktop sidecar `cutover_bootstrap` re-renders."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

# The desktop units take their launch facts as flags (`services/desktop/sidecar_launch.py`). A unit
# rendered before that names them only in its environment; re-rendering adds them to the command
# line (the machine is the target's node); the sidecars read only the flags.
_DESKTOP_KINDS: Final[frozenset[str]] = frozenset({"browser", "browser-mcp", "computer-mcp"})


def desktop_launch_args(
    kind: str, node: str, args: Sequence[str], env: Mapping[str, str]
) -> list[str]:
    """A desktop unit's daemon arguments with its launch facts as flags; other kinds unchanged."""
    out = list(args)
    if kind not in _DESKTOP_KINDS or (kind == "browser" and "--mcp-socket" not in out):
        return out
    if "--machine-name" not in out:
        out += ["--machine-name", node]
    endpoint = env.get("MEIVA_TELEMETRY_OTLP_ENDPOINT")
    if endpoint and "--otlp-endpoint" not in out:
        out += ["--otlp-endpoint", endpoint]
    return out
