"""Replace this process with an installed native binary.

The observability backends (Grafana, Loki, Tempo, Prometheus) and the OpenTelemetry collector are
vendored binaries with their own config files, not Python daemons. A managed sidecar plist runs
every sidecar through `node_entry.py --module <module> -- <args>`; this module is the module for
those binaries: `<binary> [args...]` is the whole contract, so a unit keeps the exact argv it ran
with before it was managed and its data directory stays where it was.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path


def resolve_binary(argv: Sequence[str]) -> tuple[str, list[str]]:
    if not argv:
        raise SystemExit("binary_exec: expected `<absolute binary path> [args...]`")
    binary = Path(argv[0])
    if not binary.is_absolute():
        raise SystemExit(f"binary_exec: the binary path must be absolute, got {argv[0]!r}")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise SystemExit(f"binary_exec: {binary} is not an executable file")
    return str(binary), [str(binary), *argv[1:]]


def main(argv: Sequence[str] | None = None) -> None:
    path, args = resolve_binary(sys.argv[1:] if argv is None else argv)
    os.execv(path, args)  # noqa: S606 - the validated, absolute path is the unit's own binary


if __name__ == "__main__":
    main()
