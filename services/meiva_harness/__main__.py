"""Entry point of the Meiva Harness process: ``python -m meiva_harness --spec PATH``."""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from services.meiva_harness.process import serve_spec


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one Meiva Harness process.")
    _ = parser.add_argument("--spec", type=Path, required=True, help="Closed launch spec path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not isinstance(args.spec, Path):
        _ = sys.stderr.write("Meiva harness requires a launch spec path\n")
        return 2
    clock = Clock(
        ClockConfig("UTC", None),
        timers=SYSTEM_TIMERS,
    )
    spec = args.spec
    if not spec.is_absolute():
        _ = sys.stderr.write("Meiva harness launch spec path must be absolute\n")
        return 2
    return asyncio.run(
        serve_spec(
            spec,
            clock=clock,
            rng=random.SystemRandom(),
            stdin=sys.stdin.buffer,
            stdout=sys.stdout.buffer,
        ),
    )


if __name__ == "__main__":
    raise SystemExit(main())
