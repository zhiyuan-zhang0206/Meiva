"""The host proves a Claude turn whose parallel tool results hang off their own call rows."""

from __future__ import annotations

import shutil
from pathlib import Path

from services.agent_runner.agent_host.invocation.provider.claude_record import prove_host_turn

SESSION = "79eb2d27-df7a-595d-8d55-cfac52b10225"
INPUT_KEY = "dfe5d24d031e4c50d3f590d96f73e70e93a74e9f44bcf3eeed1e5bd3361ee52f"
CLOSING_ROW = "37d8e07e-b7f9-4dcf-8537-7e077862faf0"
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
