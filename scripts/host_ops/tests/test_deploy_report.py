from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy import cli
from scripts.host_ops.host_deploy.deploy_report import (
    inspect_release,
    render_fleet_timings,
    render_stage_table,
)
from scripts.host_ops.host_deploy.fleet_config import FleetRolloutResult, HostRolloutResult
from services.agent_runner.host_deploy import HostLayout, merge_into_status

_STAGES: list[dict[str, object]] = [
    {
        "leg": "prepare",
        "name": "uv_sync",
        "started_at": "2026-12-16T12:00:01Z",
        "ended_at": "2026-12-16T12:00:21Z",
        "duration_s": 20.0,
        "status": "ok",
        "meta": {"component": "backend"},
    },
    {
        "leg": "activate",
        "name": "healthz",
        "started_at": "2026-12-16T12:00:30Z",
        "ended_at": "2026-12-16T12:00:31Z",
        "duration_s": 1.25,
        "status": "failed",
        "meta": {"error": "timeout"},
    },
]


def test_stage_table_orders_by_start_and_marks_slowest() -> None:
    table = render_stage_table(list(reversed(_STAGES)), title="T")
    lines = table.splitlines()
    assert lines[0] == "T"
    assert "uv_sync" in lines[2] and lines[2].lstrip().startswith("*")
    assert "healthz" in lines[3] and "error=timeout" in lines[3]
    assert "no stage timings" in render_stage_table([], title="Empty")


def test_fleet_timings_lists_controller_totals_and_each_host() -> None:
    host = HostRolloutResult("mini", None, ok=False, stages=tuple(_STAGES))
    result = FleetRolloutResult(
        "main",
        "a" * 40,
        "rel-aaaaaaaaaa",
        dry_run=False,
        ok=False,
        hosts=(host,),
        controller_timings={"git_sha_s": 0.1, "backend_bytes": 14000000.0},
    )
    text = render_fleet_timings(result)
    assert "Controller rel-aaaaaaaaaa: backend_bytes=1.4e+07, git_sha_s=0.1" in text
    assert "Host mini (FAILED)" in text and "uv_sync" in text


def test_inspect_release_merges_target_and_controller_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = HostLayout(tmp_path).deploy_runs_dir
    runs.mkdir(parents=True)
    _ = (runs / "rel-x.json").write_text(
        json.dumps(
            {"status": "active", "updated_at": "t", "stages": _STAGES[:1], "prune_pending": True}
        )
    )
    merge_into_status(runs / "rel-x.controller.json", [{**_STAGES[1], "leg": "controller"}])

    inspected = inspect_release(tmp_path, "rel-x")
    assert inspected is not None
    text, doc = inspected
    assert "status=active" in text and "prune: pending" in text
    stages = TypeAdapter(list[dict[str, object]]).validate_python(doc["stages"])
    assert {s["leg"] for s in stages} == {"prepare", "controller"}
    assert inspect_release(tmp_path, "rel-missing") is None

    assert cli.main(["inspect", "rel-x", "--home", str(tmp_path)]) == 0
    assert "uv_sync" in capsys.readouterr().out
    assert cli.main(["inspect", "rel-x", "--home", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["release_id"] == "rel-x"
    assert cli.main(["inspect", "rel-none", "--home", str(tmp_path)]) == 1
