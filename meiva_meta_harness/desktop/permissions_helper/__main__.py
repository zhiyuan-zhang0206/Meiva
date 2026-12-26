"""Run the helper belonging to this release, including its own Swift sources."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.options import options
from meiva_meta_harness.desktop.permissions_helper import update_helper


@dataclass(frozen=True)
class _Options:
    home: Path
    host_home: Path
    allow_provision: bool
    json: bool
    out: Path | None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(required=True).add_parser("converge")
    _ = command.add_argument("--home", type=Path, required=True)
    _ = command.add_argument("--host-home", type=Path, required=True)
    _ = command.add_argument("--allow-provision", action="store_true")
    _ = command.add_argument("--json", action="store_true")
    _ = command.add_argument(
        "--out", type=Path, help="Write the JSON result to this file instead of the console."
    )
    args = options(parser.parse_args(argv), _Options)
    return update_helper(
        home=args.home,
        host_home=args.host_home,
        allow_provision=args.allow_provision,
        as_json=args.json,
        out=args.out,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
