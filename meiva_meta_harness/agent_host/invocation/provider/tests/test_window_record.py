import json
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import SteerCommand
from base.lm.harness import (
    ContextCompacted,
    HarnessInput,
    InputInContext,
    InputRejected,
)
from base.lm.harness.session.transcript.record_file import RecordFile
from base.lm.system_note import context_window_note, wrap_system_note
from meiva_meta_harness.agent_host.invocation.provider.context_window import (
    ContextWindow,
    WindowRequest,
)
from meiva_meta_harness.agent_host.invocation.provider.window_record import WindowRecord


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
    assert record.agy_pending(tmp_path, "conv") == 7

    _write(lite, checkpoint, delivered)
    assert record.agy_pending(tmp_path, "conv") is None

    # The preferred view appears with the same checkpoint at a different byte offset.
    _write(full, {"step_index": 4, "type": "PLANNER_RESPONSE"}, checkpoint)
    assert record.agy_pending(tmp_path, "conv") is None
    assert WindowRecord().agy_pending(tmp_path, "conv") is None

    _write(full, checkpoint, delivered, {**checkpoint, "step_index": 10})
    assert record.agy_pending(tmp_path, "conv") == 10


def test_agy_pending_compaction_uses_lite_view_if_full_disappears(tmp_path: Path) -> None:
    logs = tmp_path / ".gemini/antigravity-cli/brain/conv/.system_generated/logs"
    logs.mkdir(parents=True)
    lite, full = logs / "transcript.jsonl", logs / "transcript_full.jsonl"
    _write(lite, {"step_index": 7, "type": "CHECKPOINT", "status": "DONE"})
    _write(full, {"step_index": 8, "type": "CHECKPOINT", "status": "DONE"})

    def rotate_after_stat(record: RecordFile) -> tuple[int, ...] | None:
        signature = record.watch_signature()
        full.unlink(missing_ok=True)
        return signature

    assert WindowRecord(rotate_after_stat).agy_pending(tmp_path, "conv") == 7
    assert not full.exists()


@pytest.mark.parametrize("live_steering", [False, True])
async def test_accepted_window_is_remembered_until_the_record_catches_up(
    live_steering: bool,
) -> None:
    boundary: int | None = None if live_steering else 0
    resident = ContextWindow(resumed=True)

    async def pending() -> int | None:
        return boundary

    async def render(revision: int) -> str:
        return context_window_note(revision, "Standing context")

    request = WindowRequest(render, prefilled=False)

    async def prepare(window: ContextWindow, entry: HarnessInput) -> HarnessInput:
        found = await window.check(pending)
        return await window.prepare(entry, request, boundary=found, read_compaction=pending)

    first = HarnessInput.of("opening", "First")
    sent = await prepare(resident, first)
    await resident.observe(InputInContext(first.key, "turn", 1))
    if live_steering:
        assert sent == first
        steered: list[HarnessInput] = []

        async def steer(command: SteerCommand) -> bool:
            assert command.turn_id == "turn" and command.generation == 1
            steered.append(command.input)
            return True

        await resident.observe(ContextCompacted("turn"), steer)
        (sent,) = steered
        # The compaction row is present at acknowledgement, but the note is still pending.
        boundary = 0
        await resident.observe(InputInContext(sent.key, "turn", 1))
    assert "Standing context" in sent.text

    following = HarnessInput.of("following", "Following")
    assert await prepare(resident, following) == following
    restarted = ContextWindow(resumed=True)
    assert "Standing context" in (await prepare(restarted, following)).text

    boundary = 9
    later = HarnessInput.of("later", "Later")
    assert "Standing context" in (await prepare(resident, later)).text
    await resident.observe(InputRejected(later.key, "retry fixture", 1))
    assert "Standing context" in (await prepare(resident, later)).text


async def test_an_input_the_harness_never_took_leaves_the_context_due() -> None:
    window = ContextWindow(resumed=True)
    window.compacted()

    async def render(revision: int) -> str:
        return context_window_note(revision, "Standing context")

    async def pending() -> int | None:
        return 0

    async def prepare(key: str) -> str:
        request = WindowRequest(render, prefilled=False)
        entry = HarnessInput.of(key, "Chat")
        return (await window.prepare(entry, request, boundary=0, read_compaction=pending)).text

    assert "Standing context" in await prepare("steer")
    assert "Standing context" not in await prepare("later")
    window.withdraw("steer")
    assert "Standing context" in await prepare("steer")
