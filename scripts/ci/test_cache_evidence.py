"""Bind the native CI runner to meizel's test cache plan and observation."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

from base.host.boundary.fields import str_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.options import options
from base.host.boundary.untyped import object_of


@dataclass(frozen=True)
class Lane:
    runner: str
    package: Path
    config: str
    name: str
    lock: str
    args: tuple[str, ...]


_PYTEST = Lane(
    "pytest",
    Path(),
    "pyproject.toml",
    "static",
    "uv.lock",
    (
        "--test-environment=static",
        "-q",
        "-W",
        "error::pytest.PytestUnhandledThreadExceptionWarning",
    ),
)
_VITEST = Lane(
    "vitest",
    Path("ui/web"),
    "tests/vitest.config.mts",
    "all",
    "ui/web/pnpm-lock.yaml",
    ("run", "--config=tests/vitest.config.mts"),
)


def runner_boundary(runner: str, execution: Path) -> list[str]:
    """Inputs shared by snapshots and zero-run attestations."""
    lane = _PYTEST if runner == "pytest" else _VITEST
    return [
        "--config",
        lane.config,
        "--execution",
        str(execution),
        *(f"--runner-arg={item}" for item in lane.args if not item.startswith("--config=")),
    ]


def run(
    argv: list[str], *, cwd: Path | None = None, capture: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - CI runner and fixed tooling commands
        argv, cwd=cwd, text=True, capture_output=capture, check=False
    )


def cache(
    python: str, command: str, *args: str, capture: bool = False
) -> subprocess.CompletedProcess[str]:
    return run([python, "-m", "meizel", "test-cache", command, *args], capture=capture)


def document(source: str) -> dict[str, object]:
    value = object_of(json.loads, source)
    if not is_object_dict(value):
        raise ValueError("Expected a meizel JSON object")
    return value


def _write(path: Path, value: dict[str, object]) -> None:
    _ = path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def _inventory(lane: Lane, python: str, folder: Path) -> list[str]:
    if lane.runner == "pytest":
        collected = run([python, "-m", "pytest", *lane.args, "--collect-only"], capture=True)
        collected.check_returncode()
        collected_paths = (
            line.partition("::")[0] for line in collected.stdout.splitlines() if "::" in line
        )
        return sorted(
            {path for path in collected_paths if path.endswith(".py") and Path(path).is_file()}
        )
    output = folder / "files.json"
    run(
        [
            "pnpm",
            "exec",
            "vitest",
            "list",
            *lane.args[1:],
            "--filesOnly",
            f"--json={output.resolve()}",
        ],
        cwd=lane.package,
    ).check_returncode()
    rows = object_of(json.loads, output.read_text(encoding="utf-8"))
    if not is_object_list(rows):
        raise ValueError("Expected Vitest inventory rows")
    root = Path().resolve()
    paths: set[str] = set()
    for row in rows:
        if not is_object_dict(row):
            raise ValueError("Expected a Vitest inventory row")
        paths.add(Path(str_field(row, "file")).relative_to(root).as_posix())
    return sorted(paths)


def _execution(lane: Lane, python: str, folder: Path) -> list[str]:
    if lane.runner == "pytest":
        runtime = [
            f"python={'.'.join(map(str, sys.version_info[:3]))}",
            f"pytest={version('pytest')}",
        ]
    else:
        versions = run(
            [
                "pnpm",
                "exec",
                "node",
                "-p",
                "[process.versions.node,require('vitest/package.json').version,"
                "require('vite/package.json').version].join(' ')",
            ],
            cwd=lane.package,
            capture=True,
        )
        versions.check_returncode()
        runtime = [
            f"{key}={val}"
            for key, val in zip(("node", "vitest", "vite"), versions.stdout.split(), strict=True)
        ]
    identity = [
        "--runner",
        lane.runner,
        "--package",
        lane.package.as_posix(),
    ]
    execution = str(folder / "execution.json")
    cache(
        python,
        "execution",
        *identity,
        "--config",
        lane.config,
        "--profile",
        f"ci-{lane.runner}-{lane.name}",
        "--isolated",
        "--deterministic",
        "--lockfile",
        lane.lock,
        "--out",
        execution,
        *(f"--runtime={item}" for item in runtime),
    ).check_returncode()
    return [
        *identity,
        "--lane",
        lane.name,
        *runner_boundary(lane.runner, folder / "execution.json"),
    ]


@dataclass(frozen=True)
class _Args:
    command: str
    runner: str
    output: Path
    junit: Path | None
    shards: int
    group: int
    plan_dir: Path | None


def active_selection(
    plan: dict[str, object], lines: list[str], boundary: dict[str, object]
) -> bool:
    """An artifact can select tests only for this clean checkout and invocation."""
    return (
        plan.get("decision") == "SELECTED"
        and plan.get("run") == lines
        and boundary.get("dirty") is False
        and all(
            isinstance(value := plan.get(key), str) and bool(value) and boundary.get(key) == value
            for key in ("snapshot", "invocation")
        )
    )


def _select(folder: Path, python: str, flags: list[str]) -> tuple[str, list[str]]:
    plan = document((folder / "plan.json").read_text(encoding="utf-8"))
    lines = (folder / "run-files.txt").read_text(encoding="utf-8").splitlines()
    observed = cache(python, "snapshot", *flags, capture=True)
    observed.check_returncode()
    if not active_selection(plan, lines, document(observed.stdout)):
        raise ValueError("The active selection does not match the runner")
    return str_field(plan, "plan_id"), lines


def _observe(args: _Args, lane: Lane, python: str) -> int:
    junit = args.junit or lane.package / "junit.xml"
    flags: list[str] = []
    selected: list[str] | None = None
    plan_id = ""
    try:
        flags = _execution(lane, python, args.output)
        if args.plan_dir is not None:
            plan_id, files = _select(args.plan_dir, python, flags)
            selected = files[args.group - 1 :: args.shards]
    except (OSError, ValueError, TypeError, ImportError, subprocess.SubprocessError) as error:
        print(f"::warning::Could not use {lane.runner} cache inputs: {type(error).__name__}")

    mode = "active" if selected is not None else ("full" if args.plan_dir is not None else "shadow")
    _write(
        junit.with_suffix(".selection.json"),
        {"mode": mode, "plan_id": plan_id, "empty": selected == []},
    )
    if selected == []:
        print("No selected test files in this group.")
        return 0

    if lane.runner == "pytest":
        command = [
            python,
            "-m",
            "pytest",
            *lane.args,
            "-n",
            "4",
            "--dist=loadfile",
            f"--junit-xml={junit}",
            "-o",
            "junit_family=xunit1",
        ]
        if mode == "shadow":
            command.extend(
                [
                    "--splits",
                    str(args.shards),
                    "--group",
                    str(args.group),
                    "--splitting-algorithm",
                    "least_duration",
                ]
            )
    else:
        command = ["pnpm", "exec", "vitest", *lane.args]
    if selected is not None:
        command.extend(str(Path(file).relative_to(lane.package)) for file in selected)
    if not flags:
        return run(command, cwd=lane.package).returncode
    return cache(
        python,
        "observe",
        *flags,
        "--junit",
        str(junit),
        "--evidence-out",
        str(junit.with_suffix(".json")),
        "--cwd",
        lane.package.as_posix(),
        "--",
        *command,
    ).returncode


def main(argv: list[str], python: str) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=("plan", "observe"))
    _ = parser.add_argument("runner", choices=("pytest", "vitest"))
    _ = parser.add_argument("--output", type=Path, required=True)
    _ = parser.add_argument("--junit", type=Path)
    _ = parser.add_argument("--shards", type=int, default=5)
    _ = parser.add_argument("--group", type=int, default=1)
    _ = parser.add_argument("--plan-dir", type=Path)
    args = options(parser.parse_args(argv), _Args)
    lane = _PYTEST if args.runner == "pytest" else _VITEST
    args.output.mkdir(parents=True, exist_ok=True)
    if args.command == "observe":
        return _observe(args, lane, python)
    flags = _execution(lane, python, args.output)
    passes = args.output / "passes.jsonl"
    if passes.is_file() and passes.stat().st_size:
        cache(python, "import", str(passes)).check_returncode()
    files = _inventory(lane, python, args.output)
    if not files:
        raise ValueError(f"Empty {lane.runner} inventory")
    inventory = args.output / "inventory.json"
    _write(
        inventory,
        {
            "schema": "v2",
            "runner": lane.runner,
            "package": lane.package.as_posix(),
            "config": (lane.package / lane.config).as_posix(),
            "profile": f"ci-{lane.runner}-{lane.name}",
            "files": files,
        },
    )
    result = cache(
        python,
        "plan",
        *flags,
        "--inventory",
        str(inventory),
        "--run-files-out",
        str(args.output / "run-files.txt"),
        capture=True,
    )
    result.check_returncode()
    _ = (args.output / "plan.json").write_text(result.stdout, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.executable))
