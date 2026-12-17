"""The host proves a Claude turn whose parallel tool results hang off their own call rows."""

from __future__ import annotations

import shutil
from pathlib import Path

from services.agent_runner.agent_host.invocation.provider.claude_record import prove_host_turn

SESSION = "0190a000-0000-56f7-8532-e8bf216e989b"
INPUT_KEY = "0000000000000000000000000000000000000000000000000000000000000000"
CLOSING_ROW = "0190a000-0000-42f9-80f0-f1bbe7d9cd59"
FIXTURE = (
    Path(__file__).parents[6]
    / "base/lm/harness/claude/transcript/tests/fixtures/parallel_tool_results/main.jsonl"
)


def test_the_host_proves_the_turn_from_the_record_on_disk(tmp_path: Path) -> None:
    workspace = Path("/work/parallel")
    record = tmp_path / "projects" / "-work-parallel" / f"{SESSION}.jsonl"
    record.parent.mkdir(parents=True)
    _ = shutil.copyfile(FIXTURE, record)
    proof = prove_host_turn(tmp_path, workspace, SESSION, INPUT_KEY)
    assert proof.stop_id == CLOSING_ROW and proof.session_id == SESSION
