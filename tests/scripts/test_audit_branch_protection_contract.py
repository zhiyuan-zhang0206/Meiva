from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]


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
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["pr-result"]
    assert job["name"] == "PR CI result"
    assert set(job["needs"]) == {"classify", "locality", "backend", "frontend", "rust"}
    assert "github.event.pull_request.draft == false" in job["if"]
    run = subprocess.run(  # noqa: S603 - execute the checked-in gate with fixture outcomes
        ["bash", "-e", "-c", job["steps"][0]["run"]],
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
