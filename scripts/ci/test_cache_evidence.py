"""Plan a CI test lane and capture execution evidence without changing its exit code."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import file_digest
from importlib.metadata import version
from pathlib import Path

from base.host.boundary.fields import str_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.options import options
from base.host.boundary.untyped import object_of


def read_object(path: Path) -> dict[str, object]:
    payload = object_of(json.loads, path.read_text(encoding="utf-8"))
    if not is_object_dict(payload):
        raise ValueError(f"Expected a JSON object in {path}")
    return payload


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _command(
    argv: list[str], *, cwd: Path | None = None, capture: bool = True, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed CI programs and runner arguments
        argv, cwd=cwd, check=check, capture_output=capture, text=True
    )


@dataclass(frozen=True)
class _Lane:
    runner: str
    package: Path
    config: Path
    name: str
    lockfile: Path
    args: tuple[str, ...]


_PYTEST = _Lane(
    "pytest",
    Path(),
    Path("pyproject.toml"),
    "static",
    Path("uv.lock"),
    (
        "--test-environment=static",
        "-q",
        "-W",
        "error::pytest.PytestUnhandledThreadExceptionWarning",
    ),
)
_VITEST = _Lane(
    "vitest",
    Path("ui/web"),
    Path("ui/web/tests/vitest.config.mts"),
    "all",
    Path("ui/web/pnpm-lock.yaml"),
    ("run", "--config=tests/vitest.config.mts"),
)


@dataclass(frozen=True)
class _Options:
    command: str
    runner: str
    output: Path
    shards: int
    group: int
    junit: Path | None


def _pytest_args(opts: _Options, junit: Path) -> list[str]:
    return [
        *_PYTEST.args,
        "-n",
        "4",
        "--dist=loadfile",
        f"--junit-xml={junit}",
        "-o",
        "junit_family=xunit1",
        "--splits",
        str(opts.shards),
        "--group",
        str(opts.group),
        "--splitting-algorithm",
        "least_duration",
    ]


def _identity(lane: _Lane) -> dict[str, object]:
    return {
        "schema": "v2",
        "runner": lane.runner,
        "package": lane.package.as_posix(),
        "config": lane.config.as_posix(),
        "profile": f"ci-{lane.runner}-{lane.name}",
    }


def _runtime(lane: _Lane, python_version: str) -> dict[str, str]:
    if lane.runner == "pytest":
        return {"python": python_version, "pytest": version("pytest")}
    result = _command(
        [
            "pnpm",
            "exec",
            "node",
            "-p",
            "JSON.stringify([process.versions.node, require('vitest/package.json').version,"
            "require('vite/package.json').version])",
        ],
        cwd=lane.package,
    )
    versions = object_of(json.loads, result.stdout)
    if not is_object_list(versions) or len(versions) != 3:
        raise ValueError("Expected Node, Vitest and Vite versions")
    return dict(zip(("node", "vitest", "vite"), map(str, versions), strict=True))


def _execution(lane: _Lane, env: Mapping[str, str], versions: dict[str, str]) -> dict[str, object]:
    policy = object_of(tomllib.loads, Path("meizel.policy.toml").read_text(encoding="utf-8"))
    if not is_object_dict(policy) or not is_object_dict(table := policy.get("test-cache")):
        raise ValueError("Expected the [test-cache] policy")
    keys = table.get("env")
    if not is_object_list(keys):
        raise ValueError("Expected [test-cache] env names")
    return {
        **_identity(lane),
        "runtime": versions,
        "platform": platform.system(),
        "architecture": platform.machine(),
        "dependency_identity": sha256(lane.lockfile),
        "lockfiles": [lane.lockfile.as_posix()],
        "environment": {str(key): env.get(str(key)) for key in keys},
        # Pytest uses isolated CI shards with fresh xdist processes. The Vitest config uses fork isolation.
        "isolated": True,
        "deterministic": True,
    }


def _inventory(lane: _Lane, python: str, output: Path) -> list[str]:
    if lane.runner == "pytest":
        collected = _command([python, "-m", "pytest", *_PYTEST.args, "--collect-only"]).stdout
        collected_paths = (
            line.partition("::")[0] for line in collected.splitlines() if "::" in line
        )
        return sorted(
            {path for path in collected_paths if path.endswith(".py") and Path(path).is_file()}
        )
    raw = output / "vitest-files.json"
    _ = _command(
        [
            "pnpm",
            "exec",
            "vitest",
            "list",
            *_VITEST.args[1:],
            "--filesOnly",
            f"--json={raw.resolve()}",
        ],
        cwd=lane.package,
    )
    entries = object_of(json.loads, raw.read_text(encoding="utf-8"))
    if not is_object_list(entries):
        raise ValueError("Expected the Vitest file inventory")
    root = Path().resolve()
    paths: set[str] = set()
    for entry in entries:
        if not is_object_dict(entry):
            raise ValueError("Expected a Vitest inventory row")
        paths.add(Path(str_field(entry, "file")).relative_to(root).as_posix())
    return sorted(paths)


def _plan(
    lane: _Lane, python: str, args: tuple[str, ...], output: Path, *selection: str
) -> dict[str, object]:
    result = _command(
        [
            python,
            "-m",
            "meizel",
            "test-cache",
            "plan",
            "--runner",
            lane.runner,
            "--package",
            lane.package.as_posix(),
            "--lane",
            lane.name,
            "--execution",
            str(output / "execution.json"),
            *(f"--runner-arg={arg}" for arg in args),
            *selection,
        ]
    )
    document = object_of(json.loads, result.stdout)
    if not is_object_dict(document):
        raise ValueError("Expected a meizel test cache plan")
    return document


def _boundary(lane: _Lane, python: str, args: tuple[str, ...], output: Path) -> dict[str, object]:
    # Ask meizel for its own snapshot digest and invocation identity without planning any candidates.
    empty = output / "empty-tests"
    _ = empty.write_text("", encoding="utf-8")
    plan = _plan(lane, python, args, output, "--tests-file", str(empty))
    dirty = bool(_command(["git", "status", "--porcelain", "--untracked-files=normal"]).stdout)
    return {
        "snapshot": str_field(plan, "snapshot"),
        "invocation": str_field(plan, "invocation"),
        "dirty": dirty,
    }


def _write(path: Path, document: dict[str, object]) -> None:
    _ = path.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")


def _prepare(lane: _Lane, output: Path, python_version: str, env: Mapping[str, str]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    _write(output / "execution.json", _execution(lane, env, _runtime(lane, python_version)))


def _observe(
    opts: _Options, lane: _Lane, python: str, python_version: str, env: Mapping[str, str]
) -> int:
    junit = opts.junit or lane.package / "junit.xml"
    if lane.runner == "pytest":
        args = tuple(_pytest_args(opts, junit))
        command = [python, "-m", "pytest", *args]
    else:
        args = lane.args
        command = ["pnpm", "exec", "vitest", *args]

    before = None
    try:
        _prepare(lane, opts.output, python_version, env)
        before = _boundary(lane, python, args, opts.output)
    except (OSError, ValueError, TypeError, ImportError, subprocess.SubprocessError) as error:
        print(f"::warning::Could not capture {lane.runner} shadow inputs: {type(error).__name__}")

    result = _command(command, cwd=lane.package, capture=False, check=False)
    completed_day = datetime.now(UTC).date().isoformat()
    if before is not None and junit.is_file():
        try:
            after = _boundary(lane, python, args, opts.output)
            _write(
                junit.with_suffix(".json"),
                {
                    "before": before,
                    "after": after,
                    "exit_code": result.returncode,
                    "completed_day": completed_day,
                    "report_digest": sha256(junit),
                },
            )
        except (OSError, ValueError, TypeError, ImportError, subprocess.SubprocessError) as error:
            print(
                f"::warning::Could not capture {lane.runner} shadow output: {type(error).__name__}"
            )
    return result.returncode


def main(argv: list[str], python: str, python_version: str, env: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=("plan", "observe"))
    _ = parser.add_argument("runner", choices=("pytest", "vitest"))
    _ = parser.add_argument("--output", required=True, type=Path)
    _ = parser.add_argument("--junit", type=Path)
    _ = parser.add_argument("--shards", type=int, default=5)
    _ = parser.add_argument("--group", type=int, default=1)
    opts = options(parser.parse_args(argv), _Options)
    lane = _PYTEST if opts.runner == "pytest" else _VITEST
    if opts.command == "observe":
        return _observe(opts, lane, python, python_version, env)

    _prepare(lane, opts.output, python_version, env)
    passes = opts.output / "passes.jsonl"
    if passes.is_file() and passes.stat().st_size:
        _ = _command([python, "-m", "meizel", "test-cache", "import", str(passes)])
    inventory = opts.output / "inventory.json"
    files = _inventory(lane, python, opts.output)
    if not files:
        raise ValueError(f"Empty {lane.runner} inventory")
    _write(inventory, {**_identity(lane), "files": files})
    args = (
        tuple(_pytest_args(opts, Path("tmp/junit-backend-static-1.xml")))
        if lane.runner == "pytest"
        else lane.args
    )
    plan = _plan(lane, python, args, opts.output, "--inventory", str(inventory))
    _write(opts.output / "plan.json", plan)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.executable, platform.python_version(), os.environ))
