from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TypeGuard

import pytest
import yaml

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ({"CLASSIFY": "success"}, 0),
        ({"LOCALITY": "failure"}, 1),
        ({"EXPECT_BACKEND": "true", "BACKEND": "failure"}, 1),
        ({"EXPECT_RUST": "true", "RUST": "failure"}, 1),
        ({"EXPECT_RUST": "true", "RUST": "success"}, 0),
        ({"EXPECT_RUST": "false", "RUST": "failure"}, 1),
    ],
)
def test_pr_result_requires_every_applicable_lane(results: dict[str, str], expected: int) -> None:
    path = _REPO_ROOT / ".github/workflows/ci.yml"
    # GitHub Actions' `on:` key parses as bool `True` under YAML 1.1 (`yaml.safe_load`).
    workflow = object_of(yaml.safe_load, path.read_text(encoding="utf-8"))
    assert _is_raw_dict(workflow)
    jobs = workflow["jobs"]
    assert is_object_dict(jobs)
    job = jobs["pr-result"]
    assert is_object_dict(job)
    assert job["name"] == "PR CI result"
    needs = job["needs"]
    assert is_object_list(needs)
    assert set(needs) == {"classify", "locality", "backend", "frontend", "rust"}
    condition = job["if"]
    assert isinstance(condition, str)
    assert "github.event.pull_request.draft == false" in condition
    steps = job["steps"]
    assert is_object_list(steps)
    step = steps[0]
    assert is_object_dict(step)
    script = step["run"]
    assert isinstance(script, str)
    run = subprocess.run(  # noqa: S603 - execute the checked-in gate with fixture outcomes
        ["bash", "-e", "-c", script],
        env={
            "CLASSIFY": "success",
            "LOCALITY": "success",
            "BACKEND": "skipped",
            "FRONTEND": "skipped",
            "RUST": "skipped",
            "EXPECT_FRONTEND": "false",
            "EXPECT_BACKEND": "false",
            "EXPECT_RUST": "false",
            **results,
        },
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert run.returncode == expected, run.stdout + run.stderr
