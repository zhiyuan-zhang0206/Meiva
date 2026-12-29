"""The verdicts of `ci.yml` that decide whether a pull request with a failed suite can merge."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TypeGuard, cast

import pytest
import yaml

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_OPTIONAL = ("helper-signing-smoke", "host-marks")
_CACHE_PLAN = "backend-static-cache-plan"
_CACHE_REPORT = "backend-static-cache-report"


def _dict(value: object) -> dict[str, object]:
    assert is_object_dict(value)
    return value


def _str(value: object) -> str:
    assert isinstance(value, str)
    return value


def _str_list(value: object) -> list[str]:
    assert is_object_list(value)
    assert all(isinstance(item, str) for item in value)
    return [item for item in value if isinstance(item, str)]


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _workflow_jobs() -> dict[str, dict[str, object]]:
    # GitHub Actions' `on:` key parses as bool `True` under YAML 1.1 (`yaml.safe_load`).
    document = object_of(yaml.safe_load, _WORKFLOW.read_text(encoding="utf-8"))
    assert _is_raw_dict(document)
    jobs = _dict(document["jobs"])
    return {name: _dict(job) for name, job in jobs.items()}


def _step(job: Mapping[str, object], name: str) -> dict[str, object]:
    steps = job["steps"]
    assert is_object_list(steps)
    matches = [step for raw in steps if is_object_dict(step := raw) and step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def _bash(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - checked-in verifier over closed test-owned results
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _static_cache_verdict(backend: Mapping[str, object], *, active: str, report: str) -> int:
    gate = _step(backend, "Require verified static cache selection")
    assert gate["if"] == "${{ needs.backend-static-cache-plan.outputs.active == 'true' }}"
    assert _dict(gate["env"])["VERIFIED"] == "${{ needs.backend-static-cache-report.result }}"
    return _bash(_str(gate["run"]), VERIFIED=report).returncode if active == "true" else 0


def _backend_verdict(results: dict[str, str], *, optional: str, active: str = "") -> int:
    backend = _workflow_jobs()["backend"]
    script = _str(_step(backend, "Verify backend job results")["run"])
    for output in ("run_helper_smoke", "run_host_marks"):
        script = script.replace("${{ needs.classify.outputs." + output + " }}", optional)
    for job, result in results.items():
        script = script.replace("${{ needs." + job + ".result }}", result)
    assert "${{" not in script
    return _bash(script).returncode or _static_cache_verdict(
        backend, active=active, report=results[_CACHE_REPORT]
    )


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped"])
def test_every_required_backend_job_must_succeed(outcome: str) -> None:
    results: dict[str, str] = dict.fromkeys(
        _str_list(_workflow_jobs()["backend"]["needs"]), "success"
    )
    assert _backend_verdict(results, optional="true") == 0
    for job in results.keys() - {_CACHE_PLAN, _CACHE_REPORT}:
        assert _backend_verdict(results | {job: outcome}, optional="true") == 1, job


@pytest.mark.parametrize(
    ("active", "plan_outcome"),
    [
        ("true", "success"),
        ("false", "success"),
        ("", "failure"),
        ("", "skipped"),
        ("", "cancelled"),
    ],
)
@pytest.mark.parametrize("report_outcome", ["success", "failure", "cancelled", "skipped"])
def test_static_cache_selection_requires_a_successful_report_only_when_active(
    active: str, plan_outcome: str, report_outcome: str
) -> None:
    needs = _str_list(_workflow_jobs()["backend"]["needs"])
    assert {_CACHE_PLAN, _CACHE_REPORT} <= set(needs)
    results = dict.fromkeys(needs, "success") | {
        _CACHE_PLAN: plan_outcome,
        _CACHE_REPORT: report_outcome,
    }
    expected = int(active == "true" and report_outcome != "success")
    assert _backend_verdict(results, optional="true", active=active) == expected


def test_a_lane_the_change_does_not_reach_may_be_skipped_but_not_fail() -> None:
    results: dict[str, str] = dict.fromkeys(
        _str_list(_workflow_jobs()["backend"]["needs"]), "success"
    )
    skipped = results | dict.fromkeys(_OPTIONAL, "skipped")
    assert _backend_verdict(skipped, optional="false") == 0
    for job in _OPTIONAL:
        assert _backend_verdict(skipped | {job: "failure"}, optional="false") == 1, job


@pytest.mark.parametrize(
    ("event", "backend", "cancelled", "expected"),
    [
        ("pull_request", "false", False, False),
        ("pull_request", "true", False, True),
        ("pull_request", "true", True, False),
        ("schedule", "false", False, True),
    ],
)
def test_the_backend_verdict_job_runs_whenever_the_backend_does(
    event: str, backend: str, cancelled: bool, expected: bool
) -> None:
    condition = _str(_workflow_jobs()["backend"]["if"]).removeprefix("${{").removesuffix("}}")
    closed = condition.replace("!cancelled()", str(not cancelled))
    closed = closed.replace("github.event_name", repr(event))
    closed = closed.replace("needs.classify.outputs.backend", repr(backend))
    closed = closed.replace("&&", " and ").replace("||", " or ")
    assert eval(closed.strip()) is expected  # noqa: S307 - the closed expression of the workflow


def _assert_shard_failure_verdicts(root: Path, script: str) -> None:
    """Exercise the actual shell boundary without native services or real timers."""
    binary = root / "bin"
    binary.mkdir()
    timeout = binary / "timeout"
    timeout.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    timeout.chmod(0o755)
    uv = binary / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "path = pathlib.Path('calls.json')\n"
        "calls = json.loads(path.read_text()) if path.exists() else []\n"
        "calls.append(sys.argv[1:])\n"
        "path.write_text(json.dumps(calls))\n"
        "if sys.argv[2] == 'python':\n"
        "    sys.exit(int(os.environ['PLAN_STATUS']))\n"
        "sys.exit(int(os.environ['TEST_STATUS']))\n"
    )
    uv.chmod(0o755)
    cases = [
        (23, 0, 1, 23, 0),
        (0, 2, 1, 2, 1),
        (0, 3, 1, 3, 1),
        (0, 4, 1, 4, 1),
        (0, 1, 1, 1, 1),
        (0, 1, 3, 1, 1),
        (0, 0, 1, 0, 1),
    ]
    for index, (plan_status, first, group, expected, attempts) in enumerate(cases):
        directory = root / str(index)
        directory.mkdir()
        env = {
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "PLAN_STATUS": str(plan_status),
            "TEST_STATUS": str(first),
            "GROUP": str(group),
            "GITHUB_OUTPUT": str(directory / "outputs"),
        }
        result = subprocess.run(  # noqa: S603 -- repository shell with test-owned commands
            [
                "bash",
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                "-c",
                script.replace("${{ matrix.group }}", str(group)),
            ],
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        calls = cast("list[list[str]]", json.loads((directory / "calls.json").read_text()))
        assert len(calls) == 1 + attempts
        assert sum(call[1] == "python" for call in calls) == 1


def test_a_native_shard_fails_on_planning_or_pytest(tmp_path: Path) -> None:
    run = _str(_step(_workflow_jobs()["backend-shard"], "Run pytest shard")["run"])
    _assert_shard_failure_verdicts(tmp_path, run)
