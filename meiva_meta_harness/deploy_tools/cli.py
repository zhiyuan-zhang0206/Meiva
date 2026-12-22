"""`python -m meiva_meta_harness.deploy_tools host preflight`, run by staging.

The command name and flags are the contract with the release that stages this one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from base.paths.home import user_home as resolve_user_home
from base.paths.host_home import host_home
from meiva_meta_harness.deploy_tools.plist import run_host_preflight


class _CliArgs(argparse.Namespace):
    home: Path
    out: Path


def main(argv: Sequence[str]) -> int:
    user_home = resolve_user_home().resolve()
    parser = argparse.ArgumentParser(description="Staged-release checks for a host deploy.")
    host = parser.add_subparsers(dest="command", required=True).add_parser("host")
    preflight = host.add_subparsers(dest="subcommand", required=True).add_parser(
        "preflight",
        help="Derive and validate the host plist inside the staged release during prepare.",
    )
    _ = preflight.add_argument(
        "--home",
        "--host-home",
        dest="home",
        type=Path,
        default=host_home(os.environ, user_home=user_home),
    )
    _ = preflight.add_argument("--out", type=Path, required=True)
    args = _CliArgs()
    _ = parser.parse_args(list(argv), namespace=args)
    try:
        report = run_host_preflight(args.home, args.out, user_home=user_home, uid=os.geteuid())
    except (ValueError, RuntimeError) as exc:
        # Prepare reports the last line as its failure.
        _ = sys.stderr.write(f"{exc}\n")
        return 1
    _ = sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
