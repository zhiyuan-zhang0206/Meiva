#!/usr/bin/env python3
# meiva:note
# The rule behind the `Node gateway and browser tests` job on a pull request: it runs whenever the
# pull request's selected test subset contains one of the tests that job runs, and whenever the
# selection could not bound the change.
#
# Those tests start the real host runtime and `python -m meiva_meta_harness.cli` as child processes, so the code they
# exercise is not visible in their own imports. The selector already follows that edge (a literal
# `-m package` launch runs `package/__main__.py`, see `scripts/ci/test_impact.py`), which makes
# "selected" the derived answer: no path list is kept here. A frontend-only pull request touches
# no Python these tests run and skips the job. A selection that is not a bounded subset (the whole
# suite, a shadow-mode selector, or a selector that failed) keeps the job, so a failure to decide never skips it.
#
# `PATTERNS` is the one owner of which tests the job runs; the workflow's pytest step names the same
# patterns and `test_the_workflow_job_runs_exactly_the_patterns` holds them together.

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

from base.host.boundary.options import options  # noqa: E402

PATTERNS = (
    "tests/integration/browser_http/test_node*.py",
    "meiva_meta_harness/browser_http/tests/test_node*.py",
)


def is_node_gateway_test(path: str) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in PATTERNS)


def runs_node_gateway(*, backend: bool, mode: str, decision: str, selected: Iterable[str]) -> bool:
    """Whether a pull request runs the job: backend code changed and the selection reaches its tests."""
    if not backend:
        return False
    if mode != "enforce" or decision != "SELECTED":
        return True
    return any(is_node_gateway_test(path) for path in selected)


@dataclass(frozen=True)
class Options:
    backend: str
    mode: str
    decision: str
    tests_file: Path


def main(argv: list[str]) -> int:
    """Print `run=true` or `run=false` for the workflow's step output."""
    parser = argparse.ArgumentParser(
        description="Whether a pull request runs the Node gateway tests."
    )
    parser.add_argument("--backend", required=True)
    parser.add_argument("--mode", default="")
    parser.add_argument("--decision", default="")
    parser.add_argument("--tests-file", type=Path, required=True)
    args = options(parser.parse_args(argv), Options)
    selected = (
        args.tests_file.read_text().splitlines()
        if args.mode == "enforce" and args.decision == "SELECTED" and args.tests_file.exists()
        else []
    )
    run = runs_node_gateway(
        backend=args.backend == "true", mode=args.mode, decision=args.decision, selected=selected
    )
    print(f"run={str(run).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
