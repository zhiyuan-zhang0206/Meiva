#!/usr/bin/env python3
# meiva:note
# Query or wait for genuine GitHub CI evidence; optional owner operations use the same CLI.
#
# `check_ci`, `CIResult` and `CIStatus` are stable reusable imports. Pending, missing,
# draft-skipped or unexecuted workflow evidence is never green. Limbo diagnostics
# name aged queued runs without changing that verdict.
#
# Usage:
#     .venv/bin/python scripts/ci/cli.py PR [--repo owner/repo] [--json]
#     .venv/bin/python scripts/ci/cli.py PR --wait [--timeout N]
#     .venv/bin/python scripts/ci/cli.py PR --diagnose [--json]
#     .venv/bin/python scripts/ci/cli.py PR --wait
#
# One-shot queries retain their reporting contract: pending/errors print a structured
# verdict and exit 0; settled failures exit 1. Waiting exits 0 only for ALL_PASSED,
# 1 for not-green or timeout, and 3 for persistent query errors. Explicit owner
# operations retain GitHub job re-run behavior.
# No status override is supported.

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

from base.clock import Clock
from base.host.boundary.options import options
from base.host.system.hostport import Host
from meiva_meta_harness.host.net.ports import UrlOpener
from scripts.ci.pull_requests import monitor
from scripts.ci.pull_requests.status import DEFAULT_REPO, POLL_INTERVAL


@dataclass(frozen=True)
class Options:
    # meiva:note
    # The flags `main` reads, as the parser answered them.

    pr: str | None
    repo: str
    json: bool
    wait: bool
    every: int
    timeout: int
    diagnose: bool
    rerun_failed_jobs: bool
    dry_run: bool


def _validate_common_args(args: Options, parser: argparse.ArgumentParser) -> None:
    """Shared usage validation, kept out of main()'s statement budget."""
    if args.every <= 0:
        parser.error("--every must be positive")
    if args.timeout < 0:
        parser.error("--timeout must be >= 0")
    if args.json and args.wait:
        parser.error("--json and --wait are mutually exclusive")


def _diagnose_command(args: Options, parser: argparse.ArgumentParser, *, host: Host) -> int | None:
    """Dispatch --diagnose when set; None when not set."""
    if not args.diagnose:
        return None
    if args.wait or args.rerun_failed_jobs:
        parser.error("--diagnose is exclusive with --wait/--rerun-failed-jobs")
    if args.pr is None:
        parser.error("PR number is required with --diagnose")
    from scripts.ci.pull_requests.diagnose import diagnose_pr, print_diagnosis

    diag = diagnose_pr(args.pr, args.repo, host=host)
    if args.json:
        print(json.dumps(diag, indent=2))
    else:
        print_diagnosis(diag)
    return 0


def main(
    argv: list[str],
    *,
    host: Host,
    clock: Clock,
    open_url: UrlOpener,
    env: Mapping[str, str] | None = None,
    workflows: bool,
) -> int:
    if env is None:
        env = os.environ
    p = argparse.ArgumentParser(description="Check CI status of a GitHub PR")
    p.add_argument("pr", nargs="?", help="PR number")
    p.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"owner/repo (default: {DEFAULT_REPO})",
    )
    p.add_argument("--json", action="store_true", help="Output full JSON (one-shot only)")
    p.add_argument(
        "--wait",
        action="store_true",
        help="poll until the verdict settles instead of querying once",
    )
    p.add_argument(
        "--every",
        type=int,
        default=POLL_INTERVAL,
        help=f"with --wait: poll interval in seconds (default: {POLL_INTERVAL})",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=0,
        help="with --wait: stop after N seconds still pending (0 = forever)",
    )
    p.add_argument(
        "--diagnose",
        action="store_true",
        help="diagnose why the PR's CI failed: reads the check rollup + job log "
        "tails and the queue-era synthetic test PRs, then prints classifications "
        "with suggested actions (--json for the machine-readable report). "
        "Diagnosis only — no repair action is executed.",
    )
    p.add_argument(
        "--rerun-failed-jobs",
        action="store_true",
        help="re-run the failed jobs of the PR's workflow runs once their run "
        "is completed: GitHub refuses job-level and run-level "
        "reruns alike while a run is still going (probed 2026-09-17; the docs "
        "state no such precondition), so a still-running run is reported "
        "as waiting with the recovery action. Exit 0 when all failed "
        "jobs were re-run (or none were), 5 when failures remain whose run is "
        "still going, 3 on errors. Exclusive with --wait/--json.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="with --rerun-failed-jobs: list failed jobs without re-running them",
    )
    args = options(p.parse_args(argv), Options)
    _validate_common_args(args, p)

    diagnose_rc = _diagnose_command(args, p, host=host)
    if diagnose_rc is not None:
        return diagnose_rc

    if args.rerun_failed_jobs:
        from scripts.ci.pull_requests.owner_operations import dispatch

        return dispatch(
            p,
            pr=args.pr,
            repo=args.repo,
            wait=args.wait,
            as_json=args.json,
            dry_run=args.dry_run,
            host=host,
            clock=clock,
            open_url=open_url,
            env=env,
            workflows=workflows,
        )

    if args.pr is None:
        p.error("PR number is required")
    if args.wait:
        return monitor.wait_for_verdict(
            args.pr,
            args.repo,
            args.every,
            args.timeout,
            host=host,
            clock=clock,
            workflows=workflows,
        )
    return monitor.query_once(
        args.pr, args.repo, as_json=args.json, host=host, clock=clock, workflows=workflows
    )
