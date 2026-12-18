#!/usr/bin/env python3
"""Refresh .test_durations for pytest-split duration-balanced sharding.

The nightly workflow measures eight static and eight native pytest shards using
the same flags as CI. A measurement retries its isolated shard with the same
timing seed and records JUnit only on the first attempt. The merge requires all
16 timing artifacts and atomically writes compact JSON. An
interrupted run can never leave a truncated file behind.

Run it manually to get timings on a development machine, or let the scheduled
`.github/workflows/refresh-test-durations.yml` do it daily:

    uv run python scripts/ci/refresh_test_durations.py

`refresh` (the default when no command is given) preserves the prior local,
single-runner workflow for manual use. The nightly workflow instead uses the
isolated `measure` + `merge` path. A missing or corrupt `.test_durations`
reads as empty (and is healed by a successful merge); an unexpected JSON shape
is an error, not silently rebuilt.

How the timings reach CI (cache key, restore, degradation when none exists) is described
in `scripts/ci/docs/duration-refresh.md`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, TypeGuard

from base.host.atomic_io import write_text_atomic
from base.host.boundary.options import attribute, options
from base.host.boundary.untyped import object_of

_STATIC_WORKERS = 4
_BACKEND_WORKERS = 4  # mirrors the backend-shard job (-n 4)
STATIC_SHARDS = 8
BACKEND_SHARDS = 8
_MEASUREMENT_ATTEMPTS = 3
# The exact --cov module list of the backend-shard job (ci.yml): the refresh
# carries it so the measured durations include the same tracing overhead the
# shards will pay.
BACKEND_COVERAGE_ARGS = [
    "--cov=agent",
    "--cov=meiva",
    "--cov=cli",
    "--cov=base",
    "--cov=ui",
    "--cov=ops",
    "--cov=services",
    "--cov=meiva_builtins",
]
_REPO_ROOT = Path(__file__).resolve().parents[2]
DURATIONS_PATH = _REPO_ROOT / ".test_durations"


class SuiteProcess(Protocol):
    def __call__(
        self, argv: Sequence[str], /, *, cwd: Path, check: Literal[False]
    ) -> subprocess.CompletedProcess[bytes]: ...


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_table(value: object) -> TypeGuard[dict[str, object]]:
    return _is_raw_dict(value) and all(isinstance(k, str) for k in value)


def load_durations(path: Path) -> dict[str, float]:
    """Load a pytest-split durations file; missing or corrupt -> empty dict."""
    try:
        data = object_of(json.loads, path.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        print(
            f"warning: {path} is unreadable ({exc}); treating it as empty",
            file=sys.stderr,
        )
        return {}
    if not _is_table(data):
        raise SystemExit(f"unexpected durations shape in {path}: {type(data).__name__}")
    durations: dict[str, float] = {}
    for nodeid, value in data.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SystemExit(f"non-numeric duration in {path}")
        durations[nodeid] = float(value)
    return durations


def run_suite(
    pytest_args: list[str],
    durations_path: Path,
    *,
    coverage: bool,
    run_process: SuiteProcess,
    python: str,
    junit_path: Path | None = None,
) -> int:
    """Run one suite with duration recording; return the pytest exit code.

    The suite is invoked exactly as CI runs it (same worker count, marker
    filter, least_duration algorithm, and --cov module list), so the measured durations match what shard jobs
    will experience.
    Durations go to `durations_path`, never the committed file;
    `--clean-durations` replaces that target with this run's tests only.
    """
    cmd = [
        python,
        "-m",
        "pytest",
        *pytest_args,
    ]
    if coverage:
        cmd.extend(BACKEND_COVERAGE_ARGS)
    cmd.extend(
        [
            "--store-durations",
            "--clean-durations",
            f"--durations-path={durations_path}",
        ]
    )
    if junit_path is not None:
        cmd.append(f"--junit-xml={junit_path}")
    print(f"  running: {' '.join(cmd)}")
    return run_process(cmd, cwd=_REPO_ROOT, check=False).returncode


def _seed_shard_durations(path: Path, *, target_path: Path) -> None:
    """Give each shard CI's current timing model without sharing a writable file."""
    source = load_durations(target_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(source, sort_keys=True, separators=(",", ":")) + "\n")


def _measure_shard(
    suite: str,
    group: int,
    output_path: Path,
    *,
    target_path: Path,
    run_process: SuiteProcess,
    python: str,
    junit_path: Path | None = None,
) -> int:
    """Record one CI-equivalent shard, retrying only that isolated measurement."""
    if suite == "static":
        groups = STATIC_SHARDS
        pytest_args = [
            "--test-environment=static",
            "-q",
            "-n",
            str(_STATIC_WORKERS),
            "--dist=loadfile",
            "-W",
            "error::pytest.PytestUnhandledThreadExceptionWarning",
            "--splits",
            str(groups),
            "--group",
            str(group),
            "--splitting-algorithm",
            "least_duration",
        ]
    else:
        groups = BACKEND_SHARDS
        pytest_args = [
            "-q",
            "--omit-static-tests",
            "-m",
            "not flaky",
            "-n",
            str(_BACKEND_WORKERS),
            "--dist=loadfile",
            "--splits",
            str(groups),
            "--group",
            str(group),
            "--splitting-algorithm",
            "least_duration",
        ]

    if not 1 <= group <= groups:
        print(f"{suite} group must be between 1 and {groups}, got {group}", file=sys.stderr)
        return 1
    if output_path.resolve() == target_path.resolve():
        print("shard output must not overwrite .test_durations", file=sys.stderr)
        return 1

    # meiva:note
    # Only the first attempt writes junit: a retry is a measurement device, and letting it overwrite the results would turn a first-attempt failure into a green nightly verdict.
    for attempt in range(1, _MEASUREMENT_ATTEMPTS + 1):
        _seed_shard_durations(output_path, target_path=target_path)
        result = run_suite(
            pytest_args,
            output_path,
            coverage=True,
            run_process=run_process,
            python=python,
            junit_path=junit_path if attempt == 1 else None,
        )
        if result == 0:
            return 0
        print(
            f"{suite} shard {group}/{groups} failed (exit {result}; "
            f"attempt {attempt}/{_MEASUREMENT_ATTEMPTS})",
            file=sys.stderr,
        )
    return 1


def _expected_measurement_paths(durations_dir: Path) -> list[Path] | None:
    """Return all required artifacts, or fail before an incomplete timing model publishes."""
    paths = [
        *(durations_dir / f"static-{group}.json" for group in range(1, STATIC_SHARDS + 1)),
        *(durations_dir / f"backend-{group}.json" for group in range(1, BACKEND_SHARDS + 1)),
    ]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        print(f"missing shard measurements: {', '.join(missing)}", file=sys.stderr)
        return None
    return paths


def _merge_shard_measurements(durations_dir: Path, *, target_path: Path) -> int:
    """Merge complete shard artifacts into the committed timings file atomically."""
    paths = _expected_measurement_paths(durations_dir)
    if paths is None:
        return 1

    merged: dict[str, float] = {}
    for path in paths:
        measured = load_durations(path)
        if not measured:
            print(f"empty shard measurement: {path}", file=sys.stderr)
            return 1
        duplicate_nodeids = merged.keys() & measured.keys()
        if duplicate_nodeids:
            print(
                f"duplicate test durations in shard measurements: {sorted(duplicate_nodeids)}",
                file=sys.stderr,
            )
            return 1
        merged.update(measured)

    refreshed = write_durations(merged, target_path=target_path)
    print(f"merged {len(paths)} shard measurements into {len(refreshed)} duration entries")
    return 0


def write_durations(durations: dict[str, float], *, target_path: Path) -> dict[str, float]:
    """Atomically write the canonical compact JSON format + trailing newline."""
    # pytest-split assigns unrecorded tests the known average. Dropping fast
    # measurements would therefore price them as unknown, often slow tests.
    rounded = {nodeid: round(value, 3) for nodeid, value in durations.items()}
    content = json.dumps(rounded, sort_keys=True, separators=(",", ":")) + "\n"
    write_text_atomic(target_path, content, encoding="utf-8", prefix=".test_durations.")
    return rounded


def _refresh_all(*, target_path: Path, run_process: SuiteProcess, python: str) -> int:
    previous = load_durations(target_path)
    print(f"refreshing .test_durations (previous: {len(previous)} entries)")

    with tempfile.TemporaryDirectory(prefix="durations-") as tmp:
        tmp_dir = Path(tmp)
        backend_path = tmp_dir / "backend.json"

        backend_rc = run_suite(
            [
                "-q",
                "-m",
                "not flaky",
                "-n",
                str(_BACKEND_WORKERS),
            ],
            backend_path,
            coverage=True,
            run_process=run_process,
            python=python,
        )
        if backend_rc != 0:
            print(
                f"backend suite failed (exit {backend_rc}); "
                "aborting without touching .test_durations",
                file=sys.stderr,
            )
            return 1

        refreshed = write_durations(load_durations(backend_path), target_path=target_path)

    print(
        f"wrote {len(refreshed)} entries to {target_path.name} "
        f"estimated total serial: {sum(refreshed.values()):.0f}s; "
        f"previous: {len(previous)} entries)"
    )
    return 0


@dataclass(frozen=True)
class MeasureOptions:
    suite: Literal["static", "backend"]
    group: int
    output: Path
    junit_xml: Path | None


@dataclass(frozen=True)
class MergeOptions:
    durations_dir: Path


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("refresh", help="measure the pytest suite locally (default)")

    measure = commands.add_parser("measure", help="record one isolated CI-shaped shard")
    measure.add_argument("suite", choices=("static", "backend"))
    measure.add_argument("--group", type=int, required=True)
    measure.add_argument("--output", type=Path, required=True)
    measure.add_argument(
        "--junit-xml",
        type=Path,
        default=None,
        help="where the first attempt writes its junit results",
    )

    merge = commands.add_parser("merge", help="merge all isolated shard measurements")
    merge.add_argument("--durations-dir", type=Path, required=True)
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None, *, target_path: Path, run_process: SuiteProcess, python: str
) -> int:
    """Dispatch the legacy local refresh or the nightly isolation commands."""
    parsed = _parse_args([] if argv is None else argv)
    command = attribute(parsed, "command", object)
    if command in (None, "refresh"):
        return _refresh_all(target_path=target_path, run_process=run_process, python=python)
    if command == "measure":
        measure = options(parsed, MeasureOptions)
        if measure.junit_xml is not None:
            measure.junit_xml.parent.mkdir(parents=True, exist_ok=True)
        return _measure_shard(
            measure.suite,
            measure.group,
            measure.output,
            target_path=target_path,
            run_process=run_process,
            python=python,
            junit_path=measure.junit_xml,
        )
    if command == "merge":
        return _merge_shard_measurements(
            options(parsed, MergeOptions).durations_dir, target_path=target_path
        )
    raise AssertionError(f"unhandled command: {command}")


if __name__ == "__main__":
    raise SystemExit(
        main(
            sys.argv[1:],
            target_path=DURATIONS_PATH,
            run_process=subprocess.run,
            python=sys.executable,
        )
    )
