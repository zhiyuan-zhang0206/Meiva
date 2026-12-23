# meiva:note
# `pool_ops.py` takes the home its caller resolved: `pool_dir(home)`.
#
# `meiva_builtins/features/memory/pool_ops.py` is imported by the consolidation scripts under
# `skills/scripts/` (`consolidate.py`, `arbiter_merge.py`, `gen_indexes.py`,
# `rebuild_memory_index.py`) as `meiva_builtins.features.memory.pool_ops`, so a run needs the
# checkout's venv (`meiva_builtins` importable). Each script resolves the home at its entry with
# `base.paths.home.resolve_meiva_home` (`$MEIVA_HOME`, else `~/.meiva`, which builds no Settings);
# the child process these tests run does the same and hands it to `pool_ops`. `pool_dir()` is
# a write path (git commit + push to the pool), so the
# default-home cases run under a fake HOME: nothing here can touch the user's real `~/.meiva`.
#
# Runs `pool_ops.py` in a subprocess with a from-scratch environment: the scripts run as their
# own processes, so a real process environment is the seam.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_CHILD = Path(__file__).with_name("child_pool_ops.py")


def _run(
    fn: str, env_overrides: dict[str, str], home: Path | None = None, *args: str
) -> subprocess.CompletedProcess[str]:
    # Start from a clean slate: no inherited MEIVA_* leaks from this test's own
    # process, so each case's environment is exactly what it declares.
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEIVA_")}
    if home is not None:
        env["HOME"] = str(home)
    env |= env_overrides
    return subprocess.run(  # noqa: S603 — fixed argv, repository-owned driver script
        [sys.executable, str(_CHILD), fn, *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_pool_dir_is_relative_to_the_explicit_home(tmp_path: Path) -> None:
    home = tmp_path / "dev-cluster-home"

    res = _run("pool_dir", {"MEIVA_HOME": str(home)})

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(home / "vault" / "memory")


# ── import side effects (path_imports refactor, pool_ops now a plugin submodule) ──
