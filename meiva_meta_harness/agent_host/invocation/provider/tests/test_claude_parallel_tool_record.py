"""The host proves a Claude turn whose parallel tool results hang off their own call rows."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.provider.claude_record import scan_claude_record
from meiva_meta_harness.harness.claude.delivery import key_uuid

SESSION = "0190a000-0000-56f7-8532-e8bf216e989b"
INPUT_KEY = "0000000000000000000000000000000000000000000000000000000000000000"
FIXTURE = (
    Path(__file__).parents[5]
    / "meiva_meta_harness/harness/claude/transcript/tests/fixtures/parallel_tool_results/main.jsonl"
)


def test_the_host_proves_the_turn_from_the_record_on_disk(tmp_path: Path) -> None:
    workspace = Path("/work/parallel")
    record = tmp_path / "projects" / "-work-parallel" / f"{SESSION}.jsonl"
    record.parent.mkdir(parents=True)
    _ = shutil.copyfile(FIXTURE, record)
    _context, scan = scan_claude_record(
        tmp_path,
        workspace,
        SESSION,
        (INPUT_KEY,),
        now=datetime(2026, 12, 20, tzinfo=UTC),
        writer_alive=False,
    )
    assert not scan.gaps
    (turn,) = scan.turns
    assert turn.result.session_id == SESSION
    assert turn.result.provider_turn_id == key_uuid(INPUT_KEY)
    assert turn.input_keys == (INPUT_KEY,)
    assert turn.status.value == "completed"
