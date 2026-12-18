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
        # The interpreter behind this venv, not the venv: a LaunchAgent outlives the release
        # that installed it, and node_entry.py needs only the stdlib.
        python_executable=str(Path(sys.executable).resolve()),
        clock=lambda: datetime.now(UTC),
        make_uuid=lambda: uuid.uuid4().hex,
        uid=os.getuid(),
        run_command=_run_command,
    )
    return run_cli(sys.argv[1:], ctx=ctx)


if __name__ == "__main__":
    raise SystemExit(main())
