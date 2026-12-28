from __future__ import annotations

import subprocess
from pathlib import Path


def commit_source(root: Path, message: str) -> str:
    def git(*args: str) -> str:
        # meiva:note
        # Only fixture-authored Git argument lists run in this temporary repository.
        return subprocess.run(  # noqa: S603
            [
                "git",
                "-c",
                "user.name=Daemon test",
                "-c",
                "user.email=daemon@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()

    if not (root / ".git").exists():
        git("init")
    git("commit", "--allow-empty", "-m", message)
    return git("rev-parse", "HEAD")
