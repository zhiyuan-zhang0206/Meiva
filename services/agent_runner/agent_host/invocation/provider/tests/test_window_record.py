import json
from pathlib import Path

from base.lm.system_note import context_window_note, wrap_system_note
from services.agent_runner.agent_host.invocation.provider.window_record import WindowRecord


def _write(path: Path, *rows: dict[str, object]) -> None:
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_agy_checkpoint_has_one_identity_across_transcript_views(tmp_path: Path) -> None:
    logs = tmp_path / ".gemini/antigravity-cli/brain/conv/.system_generated/logs"
    logs.mkdir(parents=True)
    lite, full = logs / "transcript.jsonl", logs / "transcript_full.jsonl"
    checkpoint: dict[str, object] = {"step_index": 7, "type": "CHECKPOINT", "status": "DONE"}
    context = context_window_note(1, "Standing context")
    delivered: dict[str, object] = {
        "step_index": 8,
        "type": "USER_INPUT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{wrap_system_note('SDK guidance')}\n\n{context}\n\nChat\n</USER_REQUEST>",
    }
    record = WindowRecord()
    _write(lite, checkpoint)
    assert record.agy_due(tmp_path, "conv")

    _write(lite, checkpoint, delivered)
    assert not record.agy_due(tmp_path, "conv")

    # The preferred view appears with the same checkpoint at a different byte offset.
    _write(full, {"step_index": 4, "type": "PLANNER_RESPONSE"}, checkpoint)
    assert not record.agy_due(tmp_path, "conv")
    assert not WindowRecord().agy_due(tmp_path, "conv")

    _write(full, checkpoint, delivered, {**checkpoint, "step_index": 10})
    assert record.agy_due(tmp_path, "conv")
