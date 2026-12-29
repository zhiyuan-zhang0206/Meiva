"""The static test shards' pass receipts in `ci.yml`."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import cast

import pytest
import yaml

from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_GROUPS = range(1, 6)


def _mapping(value: object, label: str) -> dict[str, object]:
    assert isinstance(value, dict), f"expected mapping for {label}"
    return cast("dict[str, object]", value)


def _string(value: object, label: str) -> str:
    assert isinstance(value, str), f"expected string for {label}"
    return value


def _load_workflow(path: Path) -> dict[str, object]:
    parsed = object_of(yaml.safe_load, path.read_text(encoding="utf-8"))
    return _mapping(parsed, path.name)


def _jobs(workflow: dict[str, object], name: str) -> dict[str, dict[str, object]]:
    raw = _mapping(workflow.get("jobs"), f"{name}.jobs")
    return {job_name: _mapping(job, f"{name}.jobs.{job_name}") for job_name, job in raw.items()}


def _step(job: dict[str, object], name: str) -> dict[str, object]:
    raw_steps = job.get("steps")
    assert isinstance(raw_steps, list), "expected steps list"
    matches: list[dict[str, object]] = []
    for raw_step in cast("list[object]", raw_steps):
        step = _mapping(raw_step, f"step {name!r}")
        if step.get("name") == name:
            matches.append(step)
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def _shard_report(
    tmp_path: Path,
    group: int,
    *,
    attempt: int = 1,
    classify: int = 1,
    run_id: int = 42,
    contents: str = '<testsuite><testcase name="passes"/></testsuite>',
) -> Path:
    destination = tmp_path / "tmp/static-passes"
    destination.mkdir(parents=True, exist_ok=True)
    report = destination / f"static-pass-{run_id}-{classify}-{attempt}-{group}.xml"
    report.write_text(contents)
    return report


def _verify(
    tmp_path: Path, *, classify: int = 1, current: int = 1
) -> subprocess.CompletedProcess[str]:
    backend = _jobs(_load_workflow(_CI_WORKFLOW), "ci.yml")["backend"]
    script = _string(_step(backend, "Verify static shard passes")["run"], "static pass gate")
    return subprocess.run(  # noqa: S603 - reviewed repository workflow shell
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": str(current),
            "CLASSIFY_RUN_ID": "42",
            "CLASSIFY_ATTEMPT": str(classify),
        },
        check=False,
    )


@pytest.mark.parametrize(
    ("receipt", "classify", "verdict"),
    [
        # (attempt of the plan, attempt of the shard, run) of the last shard's receipt.
        ((1, 1, 42), 1, 0),
        ((1, 2, 42), 1, 0),
        ((1, 1, 42), 2, 1),
        (None, 1, 1),
        ((1, 2, 43), 1, 1),
        ((1, 3, 42), 1, 1),
    ],
    ids=["initial", "partial-retry", "old-plan", "missing", "other-run", "future-attempt"],
)
def test_backend_requires_passes_for_the_active_plan(
    tmp_path: Path, receipt: tuple[int, int, int] | None, classify: int, verdict: int
) -> None:
    for group in _GROUPS[:-1]:
        _shard_report(tmp_path, group, classify=classify, attempt=classify)
    if receipt is not None:
        plan_attempt, attempt, run = receipt
        _shard_report(tmp_path, _GROUPS[-1], classify=plan_attempt, attempt=attempt, run_id=run)
    ran = _verify(tmp_path, classify=classify, current=2)
    assert ran.returncode == verdict, ran.stdout + ran.stderr


def test_partial_retry_takes_the_latest_receipt_of_each_shard(tmp_path: Path) -> None:
    for group in _GROUPS:
        _shard_report(tmp_path, group)
    _shard_report(tmp_path, 1, attempt=2, contents="")
    ran = _verify(tmp_path, current=2)
    assert ran.returncode == 1, ran.stdout + ran.stderr
    assert not (tmp_path / "tmp/static-verified/junit-backend-static-1.xml").exists()


def test_shadow_jobs_observe_static_pytest_without_owning_its_verdict() -> None:
    jobs = _jobs(_load_workflow(_CI_WORKFLOW), "ci.yml")
    plan = jobs["backend-static-cache-plan"]
    static = jobs["backend-static-tests"]
    report = jobs["backend-static-cache-report"]

    assert plan["continue-on-error"] is True
    assert "backend-static-cache-plan" in cast("list[str]", static["needs"])
    admission = _string(static["if"], "static admission")
    assert "needs.classify.result == 'success'" in admission
    assert "needs.backend-static-cache-plan" not in admission

    pytest_step = _string(_step(static, "Run static pytest contracts")["run"], "static pytest")
    assert "--splits ${{ strategy.job-total }} --group ${{ matrix.group }}" in pytest_step
    assert "shadow" not in pytest_step
    planned = _string(_step(plan, "Plan the whole static lane")["run"], "shadow plan")
    for option in (
        "--test-environment=static",
        "error::pytest.PytestUnhandledThreadExceptionWarning",
    ):
        assert option in pytest_step
        assert f"--pytest-arg={option}" in planned

    assert report["continue-on-error"] is True
    assert "backend-static-cache-report" not in cast("list[str]", jobs["pr-result"]["needs"])
    assert "backend-static-cache-report" not in cast("list[str]", jobs["backend"]["needs"])
    report_step = _string(
        _step(report, "Report shadow results and refresh passes")["run"], "report"
    )
    assert f"--shards {len(_GROUPS)} " in report_step
