from __future__ import annotations

import logging
import os
import subprocess
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from .cli import BridgeCliContext, run_cli


def _default_working_directory() -> Path:
    cwd = Path.cwd()
    if (cwd / "services" / "external_bridge").is_dir():
        return cwd
    pkg_root = Path(__file__).resolve().parents[2]
    if (pkg_root / "services" / "external_bridge").is_dir():
        return pkg_root
    return cwd


def _run_command(argv: Sequence[str]) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603 — launchctl args constructed by LaunchAgent helper
    return proc.returncode, proc.stdout, proc.stderr


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    ctx = BridgeCliContext(
        environ=dict(os.environ),
        home_dir=Path.home(),
        python_executable=sys.executable,
        clock=lambda: datetime.now(UTC),
        make_uuid=lambda: uuid.uuid4().hex,
        working_directory=_default_working_directory(),
        uid=os.getuid(),
        run_command=_run_command,
    )
    return run_cli(sys.argv[1:], ctx=ctx)


if __name__ == "__main__":
    raise SystemExit(main())
