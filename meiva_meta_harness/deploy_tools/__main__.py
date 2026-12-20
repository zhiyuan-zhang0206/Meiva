"""Compose the local release CLI and the Fleet command."""

import sys
from collections.abc import Sequence

from .cli import main as run_local


def main(argv: Sequence[str]) -> int:
    if argv and argv[0] == "fleet":
        from meiva_meta_harness.fleet.ops.cli import main as run_fleet

        return run_fleet(argv)
    return run_local(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
