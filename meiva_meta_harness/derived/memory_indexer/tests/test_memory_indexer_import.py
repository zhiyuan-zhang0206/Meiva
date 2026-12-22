"""Cold-import boundary guards for the memory indexer daemon."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).parents[4]
_PROBE = Path(__file__).with_name("child_daemon_import.py")


def _run_fresh_daemon_import(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Import the daemon in a fresh interpreter with an isolated unit home."""
    env = os.environ.copy()
    env["MEIVA_HOME"] = str(tmp_path)
    env.pop("MEIVA_PROCESS_PROFILE", None)
    env.pop("MEIVA_AGENT_ID", None)
    return subprocess.run(  # noqa: S603 — fixed interpreter and repository-owned code
        [sys.executable, str(_PROBE)],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def test_daemon_cold_import_completes_within_updater_budget(tmp_path: Path) -> None:
    """The daemon import must remain comfortably inside the updater timeout."""
    result = _run_fresh_daemon_import(tmp_path)

    # 20s leaves broad host variance while catching the 38–52s eager-import regression
    # before the updater's 30s timeout is reached.
    assert float(result.stdout) < 20
