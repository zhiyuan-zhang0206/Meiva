from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path


def child_environment(parent: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in parent.items() if not name.startswith("MEIVA_")}


def _git_bytes(root: Path, *argv: str) -> bytes:
    result = subprocess.run(  # noqa: S603 — fixed git argv, no shell
        ["git", "-C", str(root), *argv], capture_output=True, check=False, timeout=30
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {argv[0]} failed: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


def git(root: Path, *argv: str) -> str:
    return subprocess.check_output(["git", *argv], cwd=root, text=True).strip()  # noqa: S603


def _regular_tracked_files(root: Path) -> set[str]:
    regular: set[str] = set()
    resolved_root = root.resolve()
    for raw in _git_bytes(root, "ls-files", "-z").split(b"\0"):
        if not raw:
            continue
        rel = raw.decode()
        path = root / rel
        if path.is_symlink() or not path.is_file():
            continue
        try:
            path.resolve().relative_to(resolved_root)
        except ValueError:
            continue
        regular.add(rel)
    return regular


def index_scan_problem(root: Path) -> str | None:
    try:
        algorithm = git(root, "rev-parse", "--show-object-format")
        dirty = set(_git_bytes(root, "diff-files", "--name-only", "-z", "--").split(b"\0"))
        regular = _regular_tracked_files(root)
        for record in _git_bytes(root, "ls-files", "--stage", "-z").split(b"\0"):
            if not record:
                continue
            header, name = record.split(b"\t", 1)
            _, indexed, stage = header.split()
            path = name.decode()
            if stage != b"0" or name in dirty or path not in regular:
                continue
            data = (root / path).read_bytes()
            digest = hashlib.new(algorithm, f"blob {len(data)}\0".encode())
            digest.update(data)
            if digest.hexdigest().encode() != indexed:
                return (
                    f"meizel: working-tree bytes differ from the index for {path!r}, "
                    "which git diff-files reports as clean. Update the file mtime and "
                    "stage the intended edit before retrying."
                )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return f"meizel: could not verify scan input against the Git index: {error}"
    return None


def main(root: Path, *, python: str, environment: Mapping[str, str]) -> int:
    if (problem := index_scan_problem(root)) is not None:
        print(problem, file=sys.stderr)
        return 1
    ran = subprocess.run(  # noqa: S603
        [python, "-m", "meizel", "check"], cwd=root, env=dict(environment), check=False
    )
    return ran.returncode


if __name__ == "__main__":
    raise SystemExit(
        main(Path.cwd(), python=sys.executable, environment=child_environment(os.environ))
    )
