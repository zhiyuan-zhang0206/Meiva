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


def test_static_pytest_requires_proof_when_a_pr_uses_a_cache_selection() -> None:
    jobs = _jobs(_load_workflow(_CI_WORKFLOW), "ci.yml")
    plan = jobs["backend-static-cache-plan"]
    static = jobs["backend-static-tests"]
    report = jobs["backend-static-cache-report"]

    assert plan["continue-on-error"] is True
    assert static["needs"] == ["classify", "backend-static-cache-plan"]
    assert "needs.classify.result == 'success'" in _string(static["if"], "static condition")
    assert {"backend-static-cache-plan", "backend-static-tests"} <= set(
        cast("list[str]", report["needs"])
    )

    pytest_step = _string(_step(static, "Run static pytest contracts")["run"], "static pytest")
    assert "--shards ${{ strategy.job-total }} --group ${{ matrix.group }}" in pytest_step
    assert "scripts.ci.test_cache_evidence observe pytest" in pytest_step
    planned = _string(_step(plan, "Plan the whole static lane")["run"], "shadow plan")
    assert "scripts.ci.test_cache_evidence plan pytest" in planned

    tolerance = _string(report["continue-on-error"], "static proof tolerance")
    assert "needs.backend-static-cache-plan.outputs.active != 'true'" in tolerance
    assert "backend-static-cache-report" not in cast("list[str]", jobs["pr-result"]["needs"])
    backend = jobs["backend"]
    assert "backend-static-cache-report" in cast("list[str]", backend["needs"])
    gate = _step(backend, "Require verified static cache selection")
    assert "needs.backend-static-cache-plan.outputs.active == 'true'" in _string(
        gate["if"], "active gate"
    )
    report_step = _string(
        _step(report, "Report shadow results and refresh passes")["run"], "report"
    )
    assert f"--shards {len(_GROUPS)} " in report_step
    proof_gate = _step(report, "Require the active static selection proof")
    assert "outputs.active == 'true'" in _string(proof_gate["if"], "proof condition")


def test_only_pr_plans_with_verified_hits_can_select_tests() -> None:
    jobs = _jobs(_load_workflow(_CI_WORKFLOW), "ci.yml")
    for lane, artifact in (("backend-static", "snapshot"), ("frontend", "plan-artifact")):
        plan = jobs[f"{lane}-cache-plan"]
        outputs = _mapping(plan["outputs"], "cache plan outputs")
        active = _string(outputs["active"], "when cache selection is active")
        assert "github.event_name == 'pull_request'" in active
        assert f"steps.{artifact}.outputs.artifact-id != ''" in active
        assert "steps.plan.outputs.decision == 'SELECTED'" in active
        assert "fromJSON(steps.plan.outputs.skippable-count || '0') > 0" in active


def test_vitest_selection_has_a_required_evidence_gate() -> None:
    jobs = _jobs(_load_workflow(_CI_WORKFLOW), "ci.yml")
    frontend = jobs["frontend"]
    plan = jobs["frontend-cache-plan"]
    report = jobs["frontend-cache-report"]

    assert frontend["needs"] == ["classify", "frontend-cache-plan"]
    assert plan["needs"] == ["classify"]
    assert report["needs"] == ["classify", "frontend-cache-plan", "frontend"]
    assert plan["continue-on-error"] is True
    assert report["continue-on-error"] is True
    assert "frontend-cache-report" not in cast("list[str]", jobs["pr-result"]["needs"])
    assert "scripts.ci.test_cache_evidence observe vitest" in _string(
        _step(frontend, "Unit tests (vitest run)")["run"], "native Vitest"
    )
    verify = _step(frontend, "Verify the active Vitest evidence")
    assert "outputs.mode == 'active'" in _string(verify["if"], "active verification")
    assert "scripts.ci.test_cache_evidence plan vitest" in _string(
        _step(plan, "Plan the whole Vitest lane")["run"], "Vitest plan"
    )


def test_vitest_receipt_output_is_outside_the_input_snapshot() -> None:
    ignored = subprocess.run(
        ["git", "check-ignore", "--no-index", "ui/web/junit.json", "ui/web/junit.selection.json"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ignored.returncode == 0, ignored.stderr
    assert ignored.stdout.splitlines() == ["ui/web/junit.json", "ui/web/junit.selection.json"]
