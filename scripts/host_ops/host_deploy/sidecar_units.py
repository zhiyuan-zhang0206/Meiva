"""The launch arguments of a managed desktop sidecar `cutover_bootstrap` re-renders."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

# The desktop units take their launch facts as flags (`services/desktop/sidecar_launch.py`). A unit
# rendered before that names them only in its environment; re-rendering adds them to the command
# line (the machine is the target's node); the sidecars read only the flags.
_DESKTOP_KINDS: Final[frozenset[str]] = frozenset({"browser", "browser-mcp", "computer-mcp"})


def desktop_launch_args(kind: str, node: str, args: Sequence[str]) -> list[str]:
    """Carry forward desktop launch arguments and drop the retired collector target."""
    if kind not in _DESKTOP_KINDS:
        return list(args)
    remaining = iter(args)
    out: list[str] = []
    for arg in remaining:
        if arg == "--otlp-endpoint":
            _ = next(remaining, None)
        elif not arg.startswith("--otlp-endpoint="):
            out.append(arg)
    if (kind != "browser" or "--mcp-socket" in out) and "--machine-name" not in out:
        out.extend(["--machine-name", node])
    return out
