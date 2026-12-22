"""Split a pull request's selected static test files across CI jobs."""
# meiva:link docs/conventions/engineering/test-selection.md

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict

from meizel.api import lanes_at

_FILES_PER_SHARD = 48
_MAX_STATIC_SHARDS = 8


class _CliArgs(argparse.Namespace):
    input_path: Path = Path()
    repo: Path = Path()
    github_output: Path = Path()


class StaticMatrixRow(TypedDict):
    group: int
    digest: str
    min_tests: str


def static_shards(selected: Sequence[str], static_lane: frozenset[str]) -> list[list[str]]:
    targets = sorted({path.strip() for path in selected} & static_lane)
    if not targets:
        return [[]]
    groups = min(_MAX_STATIC_SHARDS, math.ceil(len(targets) / _FILES_PER_SHARD))
    return [targets[start::groups] for start in range(groups)]


def publish_static_plan(directory: Path, shards: Sequence[Sequence[str]]) -> list[StaticMatrixRow]:
    rows: list[StaticMatrixRow] = []
    for group, paths in enumerate(shards, start=1):
        payload = "".join(f"{path}\n" for path in paths).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        (directory / f"static-{group}.txt").write_bytes(payload)
        rows.append({"group": group, "digest": digest, "min_tests": "1" if paths else "0"})
        print(f"static selection: group={group} files={len(paths)} sha256={digest}")
    all_paths = sorted(path for shard in shards for path in shard)
    digest = hashlib.sha256("".join(f"{path}\n" for path in all_paths).encode("utf-8")).hexdigest()
    print(f"static selection: groups={len(shards)} files={len(all_paths)} sha256={digest}")
    return rows


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--in", dest="input_path", type=Path, required=True)
    _ = parser.add_argument("--repo", type=Path, default=Path())
    _ = parser.add_argument("--github-output", type=Path, required=True)
    args = parser.parse_args(list(argv), namespace=_CliArgs())

    selected = args.input_path.read_text(encoding="utf-8").splitlines()
    shards = static_shards(selected, lanes_at(args.repo.resolve()).static)
    matrix = publish_static_plan(args.input_path.parent, shards)
    with args.github_output.open("a", encoding="utf-8") as handle:
        _ = handle.write(f"matrix={json.dumps({'include': matrix})}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
