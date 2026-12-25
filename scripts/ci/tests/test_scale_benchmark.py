"""Smoke and invariant tests for `scripts/ci/scale_benchmark.py`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from scripts.ci import scale_benchmark


def _assert_mesh_report(report: dict[str, object]) -> None:
    assert report["mode"] == "quick"
    assert report["failures"] == []
    mesh = cast("dict[str, object]", report["mesh"])
    inv = cast("dict[str, object]", mesh["invariants"])
    assert inv["message_loss"] == 0
    assert inv["duplicate_deliveries"] == 0
    assert inv["projection_gaps"] == 0
    assert inv["duplicates_missed"] == 0
    assert inv["messages_projected"] == inv["messages_expected"]
    lat = cast("dict[str, float]", mesh["latency_ms"])
    assert 0.0 < lat["p50"] <= lat["p95"] <= lat["p99"]
    assert int(cast("int", mesh["steers_attempted"])) > 0


def _assert_roster_report(report: dict[str, object]) -> None:
    roster = cast("dict[str, object]", report["roster"])
    points = cast("list[dict[str, object]]", roster["points"])
    assert [pt["total_agents"] for pt in points] == [20, 50, 100]
    for pt in points:
        warm_opens = cast("dict[str, int]", pt["warm_opens_5_calls"])
        cold_opens = cast("dict[str, int]", pt["cold_opens"])
        assert warm_opens["agent_db"] == 0
        assert warm_opens["host_db"] == 0
        assert cold_opens["host_db"] == 1


def test_scale_benchmark_quick_mode_outputs_valid_json_and_markdown(tmp_path: Path) -> None:
    json_out = tmp_path / "bench.json"
    md_out = tmp_path / "bench.md"
    code = scale_benchmark.main(
        ["--quick", "--json-out", str(json_out), "--markdown-out", str(md_out)]
    )
    assert code == 0
    report = cast("dict[str, object]", json.loads(json_out.read_text(encoding="utf-8")))
    _assert_mesh_report(report)
    _assert_roster_report(report)

    markdown = md_out.read_text(encoding="utf-8")
    assert "Curve A — Agent Mesh Messaging" in markdown
    assert "Curve B — `read_roster` Scaling Slope" in markdown


def test_check_invariants_rejects_projection_gap_and_loss() -> None:
    bad_invariants = scale_benchmark.MeshInvariants(
        messages_expected=10,
        messages_in_inbox=10,
        messages_projected=9,
        messages_delivered=9,
        message_loss=1,
        duplicate_deliveries=0,
        projection_gaps=1,
        duplicates_missed=0,
    )
    failures = scale_benchmark.check_invariants(bad_invariants)
    assert any("message_loss=1" in item for item in failures)
    assert any("projection_gaps=1" in item for item in failures)
    assert any("messages_projected=9" in item for item in failures)
