"""`python -m mmhr.deploy_tools host preflight`, run by staging, activation and start.

The command name, its flags and `HostUnits` in `--out` are the contract with the `meiva-root` that
runs it, which may be of an older release.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from base.paths.home import user_home as resolve_user_home
from base.paths.host_home import host_home
from mmhr.deploy_tools.plist import run_host_preflight
from mmhr.host_deploy import write_bytes_atomic


class _CliArgs(argparse.Namespace):
    home: Path
    out: Path


def main(argv: Sequence[str]) -> int:
    user_home = resolve_user_home().resolve()
    parser = argparse.ArgumentParser(description="Staged-release checks for a host deploy.")
    host = parser.add_subparsers(dest="command", required=True).add_parser("host")
    preflight = host.add_subparsers(dest="subcommand", required=True).add_parser(
        "preflight",
        help="Make and check the units of every service from host.json; install nothing.",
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
        units = run_host_preflight(
            args.home, user_home=user_home, uid=os.geteuid(), platform=sys.platform
        )
        write_bytes_atomic(args.out, units.model_dump_json().encode(), mode=0o600)
    except (ValueError, RuntimeError) as exc:
        # The caller reports the last line as its failure.
        _ = sys.stderr.write(f"{exc}\n")
        return 1
    for line in (*(f"{unit.kind}: {unit.label}" for unit in units.units), *units.problem_lines()):
        _ = sys.stdout.write(f"{line}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
