from __future__ import annotations

import json
from pathlib import Path

from base.host.boundary.untyped import object_of
from scripts.harness_lab.agy_fixtures import (
    AGY_SCENARIOS,
    render_agy_fixture,
    verify_agy_fixture,
)
from scripts.harness_lab.sanitize import find_leaks

_FIXTURE_ROOT = Path(__file__).resolve().parent.parent / "fixtures" / "antigravity"


def test_all_antigravity_fixtures_match_generator_and_have_no_leaks() -> None:
    for name, spec in sorted(AGY_SCENARIOS.items()):
        stream_jsonl, record_jsonl, meta = render_agy_fixture(spec)
        fixture_dir = _FIXTURE_ROOT / name
        assert (fixture_dir / "stream.jsonl").read_text(encoding="utf-8") == stream_jsonl
        assert (fixture_dir / "record.jsonl").read_text(encoding="utf-8") == record_jsonl
        on_disk_meta = object_of(json.loads, (fixture_dir / "source.json").read_text("utf-8"))
        assert on_disk_meta == meta
        assert find_leaks(stream_jsonl + record_jsonl, ("/Users/", "sk-ant-", "Bearer ")) == []


def test_antigravity_fixture_ledger_statuses() -> None:
    assert verify_agy_fixture("transient_error_retry_recover") == ("completed",)
    assert verify_agy_fixture("terminal_planner_failure_blank_error") == ("open",)
    assert verify_agy_fixture("terminal_error_exhausted_retries") == ("failed", "completed")
    assert verify_agy_fixture("subagent_timer_crash_tail") == ("completed", "completed", "open")
    assert verify_agy_fixture("corrupt_final_jsonl_restart_recovery") == (
        "completed",
        "completed",
    )
    assert verify_agy_fixture("control_char_prompt_roundtrip") == ("completed",)
    assert verify_agy_fixture("visibility_split_and_non_human_wake") == (
        "completed",
        "completed",
    )
