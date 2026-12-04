from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_TEST = _ROOT / "gateway/tests/history/test_runtime_timeline_i3_fixture.py"
DEFAULT_OUTPUT = _ROOT / "tests/fixtures/runtime_timeline/i3_working_clock_scenario.json"


class _Options(argparse.Namespace):
    check: bool
    output: Path


class _FixtureOptions:
    def pytest_addoption(self, parser: pytest.Parser) -> None:
        parser.addoption("--runtime-timeline-fixture-output", action="store")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Export the host and gateway I3 timeline fixture.")
    _ = parser.add_argument("output", type=Path, nargs="?", default=DEFAULT_OUTPUT)
    _ = parser.add_argument("--check", action="store_true")
    options = _Options()
    _ = parser.parse_args(argv, namespace=options)
    args = ["-q", str(_TEST)]
    if not options.check:
        args.extend(("--runtime-timeline-fixture-output", str(options.output.resolve())))
    return int(pytest.main(args, plugins=[_FixtureOptions()]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
