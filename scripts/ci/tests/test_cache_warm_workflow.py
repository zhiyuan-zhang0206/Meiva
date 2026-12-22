"""Contract of the dependency cache warm-up workflow."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import yaml

_WARM_WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "cache-warm.yml"


def test_warm_workflow_concurrency_and_dep_gate_contract() -> None:
    warm = cast("dict[str, object]", yaml.safe_load(_WARM_WORKFLOW.read_text(encoding="utf-8")))
    assert cast("dict[str, object]", warm["concurrency"])["cancel-in-progress"] is True

    jobs = cast("dict[str, dict[str, object]]", warm["jobs"])
    steps = cast("list[dict[str, str]]", jobs["decide"]["steps"])
    [decide_run] = [
        step["run"]
        for step in steps
        if step.get("name") == "Check whether dependency cache inputs changed since last green run"
    ]
    for dep_path in (
        "uv.lock",
        ".python-version",
        ".pre-commit-config.yaml",
        "ui/web/pnpm-lock.yaml",
        ".github/actions/*",
        ".github/workflows/cache-warm.yml",
    ):
        assert dep_path in decide_run

    assert set(jobs) == {"decide", "python", "node", "native"}
    for job_name in ("python", "node", "native"):
        assert jobs[job_name]["needs"] == ["decide"]
        assert "needs.decide.outputs.warm_deps == 'true'" in cast("str", jobs[job_name]["if"])
