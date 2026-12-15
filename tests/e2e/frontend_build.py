from __future__ import annotations

import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from tests.e2e.process_support import proc_log_tail

PNPM = ("pnpm", "--config.verify-deps-before-run=false")


def pnpm_run(script: str, *arguments: str) -> list[str]:
    return [*PNPM, "run", script, *arguments]


def build_frontend(source: Path, build_dir: Path, *, env: Mapping[str, str], log: Path) -> None:
    if build_dir.exists():
        shutil.rmtree(build_dir)
    shutil.copytree(
        source,
        build_dir,
        ignore=shutil.ignore_patterns(
            "node_modules", ".next", ".builds", "coverage", "*.log", "tsconfig.tsbuildinfo"
        ),
    )
    (build_dir / "node_modules").symlink_to(Path("../../node_modules"))

    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as stream:
        result = subprocess.run(  # noqa: S603
            pnpm_run("build"),
            cwd=str(build_dir),
            env=dict(env),
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"pnpm run build failed (exit {result.returncode}); last lines of {log}:\n"
            + proc_log_tail(str(log))
        )
