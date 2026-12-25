"""The host proves a Claude turn whose parallel tool results hang off their own call rows."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

from base.lm.harness.claude.delivery import key_uuid
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    scan_claude_record,
)

SESSION = "0f000003-0000-4000-8000-0f0000000003"
INPUT_KEY = "parallel-tool-results-input"
FIXTURE = (
    Path(__file__).parents[5]
    / "base/lm/harness/claude/transcript/tests/fixtures/parallel_tool_results/main.jsonl"
)


def test_the_host_proves_the_turn_from_the_record_on_disk(tmp_path: Path) -> None:
    workspace = Path("/example/parallel")
    record = tmp_path / "projects" / "-example-parallel" / f"{SESSION}.jsonl"
    record.parent.mkdir(parents=True)
    _ = shutil.copyfile(FIXTURE, record)
    _context, scan = scan_claude_record(
        tmp_path,
        workspace,
        SESSION,
        (INPUT_KEY,),
        now=datetime(2026, 1, 2, tzinfo=UTC),
        writer_alive=False,
    )
    assert not scan.gaps
    (turn,) = scan.turns
    assert turn.result.session_id == SESSION
    assert turn.result.provider_turn_id == key_uuid(INPUT_KEY)
    assert turn.input_keys == (INPUT_KEY,)
    assert turn.status.value == "completed"
