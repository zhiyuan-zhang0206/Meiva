from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from scripts.audit.analysis import app_provided_checks, expected_checks

_REPO_ROOT = Path(__file__).resolve().parents[2]


# meiva:note
# What makes the declaration consistent with the workflow that must carry it: every required check is
# either a job in `ci.yml` or an app-provided check, a job the workflow does carry must not also be
# exempted, and an exemption must describe a check that is actually required. Each mistake is silent
# on its own — a missing job never runs, a shadowed exemption excuses a job that does exist, and a
# stray exemption is a licence waiting to be used. The predicate lives here because it guards a
# declaration against a workflow; nothing at runtime asks it anything.
def _contract_problems(
    expected: frozenset[str], app_provided: frozenset[str], job_names: frozenset[str]
) -> list[str]:
    problems: list[str] = []
    shadowed = sorted(app_provided & job_names)
    if shadowed:
        problems.append(f"app-provided checks that are also workflow jobs: {', '.join(shadowed)}")
    missing = sorted(expected - job_names - app_provided)
    if missing:
        problems.append(f"required checks missing from the workflow: {', '.join(missing)}")
    strayed = sorted(app_provided - expected)
    if strayed:
        problems.append(f"app-provided checks that are not required: {', '.join(strayed)}")
    return problems


def _job_names() -> frozenset[str]:
    ci_path = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
    document = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    jobs = cast("dict[str, dict[str, Any]]", document["jobs"])
    return frozenset(str(job["name"]) for job in jobs.values() if "name" in job)


def test_the_contract_names_only_workflow_jobs_and_declared_app_checks() -> None:
    assert _contract_problems(expected_checks(), app_provided_checks(), _job_names()) == []


# meiva:note
# Each of these is a mutation of the real contract: if any of them stops reported, the exemption
# mechanism has become a licence to name a check that nothing carries.
def test_a_required_check_that_no_job_carries_is_a_problem() -> None:
    problems = _contract_problems(frozenset({"a", "b"}), frozenset(), frozenset({"a"}))
    assert problems == ["required checks missing from the workflow: b"]


def test_an_exemption_for_a_real_job_name_is_a_problem() -> None:
    problems = _contract_problems(
        frozenset({"classify change"}),
        frozenset({"classify change"}),
        frozenset({"classify change"}),
    )
    assert problems == ["app-provided checks that are also workflow jobs: classify change"]


def test_an_exemption_that_is_not_required_is_a_problem() -> None:
    problems = _contract_problems(frozenset({"a"}), frozenset({"spare"}), frozenset({"a"}))
    assert problems == ["app-provided checks that are not required: spare"]


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ({"CLASSIFY": "success"}, 0),
        ({"CLASSIFY": "cancelled"}, 1),
        ({"LOCALITY": "failure"}, 1),
        ({"LOCALITY": "skipped"}, 1),
        ({"EXPECT_FRONTEND": "true", "FRONTEND": "success"}, 0),
        ({"EXPECT_FRONTEND": "true"}, 1),
        ({"BROAD": "true", "BACKEND": "success", "E2E": "success"}, 0),
        ({"BROAD": "true", "BACKEND": "success", "E2E": "failure"}, 1),
        ({"BACKEND": "failure"}, 1),
    ],
)
def test_pr_result_requires_every_applicable_lane(results: dict[str, str], expected: int) -> None:
    path = _REPO_ROOT / ".github/workflows/ci.yml"
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["pr-result"]
    assert job["name"] == "PR CI result"
    assert set(job["needs"]) == {"classify", "locality", "backend", "frontend", "e2e-gate"}
    assert "github.event.pull_request.draft == false" in job["if"]
    run = subprocess.run(  # noqa: S603 - execute the checked-in gate with fixture outcomes
        ["bash", "-e", "-c", job["steps"][0]["run"]],
        env={
            "CLASSIFY": "success",
            "LOCALITY": "success",
            "BACKEND": "skipped",
            "FRONTEND": "skipped",
            "EXPECT_FRONTEND": "false",
            "E2E": "skipped",
            "BROAD": "false",
            **results,
        },
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert run.returncode == expected, run.stdout + run.stderr


def test_every_pull_request_checks_the_locality_of_the_whole_tree() -> None:
    path = _REPO_ROOT / ".github/workflows/ci.yml"
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["locality"]
    # Neither the job nor its check depends on which files the change touches.
    assert "needs" not in job
    assert job["if"] == (
        "${{ github.event_name != 'pull_request' || github.event.pull_request.draft == false }}"
    )
    command = "uv run --no-sync python -m meizel check"
    [check] = [step for step in job["steps"] if step.get("run") == command]
    assert "if" not in check


@pytest.mark.parametrize(
    ("classify", "suite", "static", "expected"),
    [
        ("success", "success", "skipped", 0),
        ("success", "skipped", "success", 0),
        ("success", "failure", "skipped", 1),
        ("success", "cancelled", "skipped", 1),
        ("failure", "skipped", "skipped", 1),
        ("success", "skipped", "failure", 1),
    ],
)
def test_e2e_gate_passes_only_a_successful_classification_and_green_or_skipped_suite(
    classify: str,
    suite: str,
    static: str,
    expected: int,
) -> None:
    path = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    script = workflow["jobs"]["e2e-gate"]["steps"][0]["run"]
    result = subprocess.run(  # noqa: S603 — the checked-in flag-only gate script
        ["bash", "-c", script],
        env={"CLASSIFY": classify, "SUITE": suite, "STATIC": static},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == expected, result.stderr


def test_ci_pull_request_trigger_includes_ready_for_review() -> None:
    ci_path = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
    document = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    triggers = cast("dict[str, Any]", document["on" if "on" in document else True])
    pr_trigger = cast("dict[str, Any]", triggers["pull_request"])
    assert pr_trigger["types"] == ["opened", "synchronize", "reopened", "ready_for_review"]
