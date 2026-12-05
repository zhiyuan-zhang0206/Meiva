from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import time_machine

_NEXT_LOCAL = re.compile(
    r"next:(?P<zone>[A-Za-z_]+(?:/[A-Za-z_+-]+)*)@(?P<hour>\d{2}):(?P<minute>\d{2})"
)
_AHEAD = re.compile(r"in:(?P<hours>\d+(?:\.\d+)?)h")
_TRAVELLER = pytest.StashKey[time_machine.travel]()


def resolve_clock_at(spec: str, now: Callable[[], datetime]) -> datetime:
    ahead = _AHEAD.fullmatch(spec)
    if ahead is not None:
        return now().astimezone(UTC) + timedelta(hours=float(ahead["hours"]))
    match = _NEXT_LOCAL.fullmatch(spec)
    if match is None:
        instant = datetime.fromisoformat(spec)
        if instant.tzinfo is None:
            raise ValueError(f"--clock-at {spec!r} names no zone; write it with Z or an offset")
        return instant.astimezone(UTC)
    zone = ZoneInfo(match["zone"])
    at = time(int(match["hour"]), int(match["minute"]))
    local_now = now().astimezone(zone)
    candidate = datetime.combine(local_now.date(), at, tzinfo=zone)
    if candidate <= local_now:
        candidate = datetime.combine(local_now.date() + timedelta(days=1), at, tzinfo=zone)
    return candidate.astimezone(UTC)


NIGHTLY_POINTS = {
    "utc-evening": "next:UTC@23:30",
    "utc-after-midnight": "next:UTC@00:30",
    "shanghai-evening": "next:Asia/Shanghai@23:30",
    "shanghai-after-midnight": "next:Asia/Shanghai@00:30",
    "los-angeles-evening": "next:America/Los_Angeles@23:30",
    "los-angeles-after-midnight": "next:America/Los_Angeles@00:30",
}


def nightly_instants(now: Callable[[], datetime]) -> dict[str, str]:
    moment = now()
    return {
        name: resolve_clock_at(spec, lambda: moment).isoformat()
        for name, spec in NIGHTLY_POINTS.items()
    }


def read_baseline(path: Path) -> frozenset[str]:
    return frozenset(
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    )


@dataclass
class _Judge:
    instant: datetime
    baseline: frozenset[str] | None
    report: Path | None
    failed: set[str] = field(default_factory=set[str])
    passed: set[str] = field(default_factory=set[str])
    collection_failed: set[str] = field(default_factory=set[str])

    def unexpected(self) -> list[str]:
        return sorted((self.failed - (self.baseline or frozenset())) | self.collection_failed)

    def fixed(self) -> list[str]:
        return sorted(((self.baseline or frozenset()) - self.failed) & self.passed)

    def pytest_report_header(self) -> str:
        return f"clock-shift: wall clock starts at {self.instant.isoformat()} and ticks"

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.failed.add(report.nodeid)
            self.collection_failed.add(report.nodeid)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.failed:
            self.failed.add(report.nodeid)
        elif report.when == "call" and report.passed:
            self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if self.report is not None:
            self.report.write_text("".join(f"{node}\n" for node in sorted(self.failed)), "utf-8")
        if (
            self.baseline is not None
            and exitstatus == pytest.ExitCode.TESTS_FAILED
            and self.failed
            and not self.unexpected()
        ):
            session.exitstatus = pytest.ExitCode.OK

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        if self.baseline is None:
            return
        terminalreporter.section("clock-shift baseline")
        terminalreporter.write_line(
            f"{len(self.unexpected())} failure(s) outside the baseline; "
            f"{len(self.fixed())} baseline entr(ies) now pass"
        )
        for node in self.unexpected():
            terminalreporter.write_line(f"NEW {node}")
        for node in self.fixed():
            terminalreporter.write_line(f"FIXED (delete it from the baseline) {node}")


def added_entries(base: str, head: str) -> list[str]:
    def entries(text: str) -> frozenset[str]:
        return frozenset(
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )

    return sorted(entries(head) - entries(base))


def main(argv: list[str]) -> int:
    if argv == ["points"]:
        sys.stdout.write(json.dumps(nightly_instants(lambda: datetime.now(UTC))) + "\n")
        return 0
    if len(argv) != 3 or argv[0] != "ratchet":
        sys.stdout.write(
            "usage: python -m tests.fixtures.clock_shift ratchet BASE_FILE HEAD_FILE\n"
        )
        return 2
    added = added_entries(
        Path(argv[1]).read_text(encoding="utf-8"), Path(argv[2]).read_text(encoding="utf-8")
    )
    for node in added:
        sys.stdout.write(f"ADDED {node}\n")
    if added:
        sys.stdout.write(f"{len(added)} entr(ies) added to a baseline that may only shrink\n")
        return 1
    return 0


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("Meiva clock shift")
    group.addoption(
        "--clock-at",
        metavar="WHEN",
        default=None,
        help="Run under a shifted wall clock: an ISO instant with a zone, next:<ZONE>@HH:MM or in:<N>h.",
    )
    group.addoption(
        "--clock-baseline",
        metavar="FILE",
        default=None,
        help="Pass when every failure is listed in FILE (one node id per line).",
    )
    group.addoption(
        "--clock-report",
        metavar="FILE",
        default=None,
        help="Write the node ids that failed to FILE, in the baseline's own format.",
    )


def pytest_configure(config: pytest.Config) -> None:
    spec: str | None = config.getoption("clock_at")
    if spec is None:
        return
    instant = resolve_clock_at(spec, lambda: datetime.now(UTC))
    traveller = time_machine.travel(instant, tick=True)
    traveller.start()
    config.stash[_TRAVELLER] = traveller
    baseline_path: str | None = config.getoption("clock_baseline")
    report_path: str | None = config.getoption("clock_report")
    if hasattr(config, "workerinput"):
        return
    config.pluginmanager.register(
        _Judge(
            instant=instant,
            baseline=None if baseline_path is None else read_baseline(Path(baseline_path)),
            report=None if report_path is None else Path(report_path),
        ),
        "clock-shift-judge",
    )


def pytest_unconfigure(config: pytest.Config) -> None:
    traveller = config.stash.get(_TRAVELLER, None)
    if traveller is not None:
        traveller.stop()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
