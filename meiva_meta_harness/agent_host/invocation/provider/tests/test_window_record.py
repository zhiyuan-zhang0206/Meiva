import json
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import SteerCommand
from base.lm.harness import (
    ContextCompacted,
    HarnessInput,
    InputInContext,
    InputRejected,
    ToolUse,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.transcript.record_file import RecordFile
from base.lm.system_note import context_window_key, context_window_note, wrap_system_note
from meiva_meta_harness.agent_host.invocation.provider.context_window import (
    ContextWindow,
    RefreshPoint,
)
from meiva_meta_harness.agent_host.invocation.provider.records.window_record import WindowRecord


def _write(path: Path, *rows: dict[str, object]) -> None:
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_agy_checkpoint_has_one_identity_across_transcript_views(tmp_path: Path) -> None:
    logs = tmp_path / ".gemini/antigravity-cli/brain/conv/.system_generated/logs"
    logs.mkdir(parents=True)
    lite, full = logs / "transcript.jsonl", logs / "transcript_full.jsonl"
    checkpoint: dict[str, object] = {"step_index": 7, "type": "CHECKPOINT", "status": "DONE"}
    context = context_window_note("Standing context")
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


def _claude_rows(note: str) -> tuple[dict[str, object], ...]:
    row: dict[str, object] = {"sessionId": "s", "timestamp": "2026-12-24T00:00:00Z"}
    return (
        {**row, "type": "system", "subtype": "compact_boundary", "uuid": "b"},
        {**row, "type": "user", "uuid": "u", "message": {"role": "user", "content": note}},
    )


def _codex_rows(note: str) -> tuple[dict[str, object], ...]:
    stamp = "2026-12-24T00:00:00Z"
    completed: dict[str, object] = {
        "type": "item_completed",
        "thread_id": "s",
        "turn_id": "turn",
        "started_at_ms": 1,
        "completed_at_ms": 2,
        "item": {
            "type": "UserMessage",
            "id": "i",
            "client_id": "key",
            "content": [{"type": "text", "text": note}],
        },
    }
    return (
        {"timestamp": stamp, "type": "compacted", "payload": {"message": ""}},
        {"timestamp": stamp, "type": "event_msg", "payload": completed},
    )


def _agy_rows(note: str) -> tuple[dict[str, object], ...]:
    request = f"<USER_REQUEST>\n{note}\n</USER_REQUEST>"
    return (
        {"step_index": 1, "type": "CHECKPOINT", "status": "DONE"},
        {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "content": request},
    )


# meiva:note
# A session keeps the headings it was given. After an update its record must still say that the window
# compacted last has its context, whichever version wrote it and in each provider's own format.
@pytest.mark.parametrize(
    "note",
    [
        context_window_note("Standing context"),
        wrap_system_note("Standing context from Meiva Meta-Harness (MMH):\n\nStanding context"),
        wrap_system_note("Notice from MMH (context window 1)\n\nStanding context"),
        wrap_system_note("Notice from MMH (turn guidance):\n\nStanding context"),
    ],
)
def test_a_recorded_note_answers_the_compaction_before_it(tmp_path: Path, note: str) -> None:
    sessions = tmp_path / "sessions/2026/12/24"
    logs = tmp_path / ".gemini/antigravity-cli/brain/s/.system_generated/logs"
    records = (
        (project_record_path(tmp_path, tmp_path, "s"), _claude_rows(note)),
        (sessions / "rollout-2026-12-24T00-00-00-s.jsonl", _codex_rows(note)),
        (logs / "transcript.jsonl", _agy_rows(note)),
    )

    def due() -> list[bool]:
        record = WindowRecord()
        boundaries = (
            record.claude_pending(tmp_path, tmp_path, "s"),
            record.codex_pending(tmp_path, "s"),
            record.agy_pending(tmp_path, "s"),
        )
        return [boundary is not None for boundary in boundaries]

    for path, rows in records:
        path.parent.mkdir(parents=True)
        _write(path, rows[0])
    assert due() == [True, True, True]
    for path, rows in records:
        _write(path, *rows)
    assert due() == [False, False, False]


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
    resident = ContextWindow(resumed=True, refresh_at=RefreshPoint.COMPACTION)
    steered: list[HarnessInput] = []

    async def steer(command: SteerCommand) -> bool:
        assert command.turn_id == "turn" and command.generation == 1
        steered.append(command.input)
        return True

    async def pending() -> int | None:
        return boundary

    async def render(revision: int) -> str:
        return context_window_note("Standing context")

    async def prepare(window: ContextWindow, entry: HarnessInput) -> HarnessInput:
        found = await window.check(pending)
        lead = await window.offer(entry.key, render, boundary=found, read_compaction=pending)
        return entry if lead is None else HarnessInput.of(entry.key, f"{lead}\n\n{entry.text}")

    first = HarnessInput.of("opening", "First")
    sent = await prepare(resident, first)
    await resident.observe(TurnStarted("turn", TurnOrigin.INPUT, (first.key,), 1), steer)
    await resident.observe(InputInContext(first.key, "turn", 1), steer)
    if live_steering:
        assert sent == first
        await resident.observe(ContextCompacted("turn"), steer)
        (sent,) = steered
        # The compaction row is present at acknowledgement, but the note is still pending.
        boundary = 0
        await resident.observe(InputInContext(sent.key, "turn", 1), steer)
    assert "Standing context" in sent.text

    following = HarnessInput.of("following", "Following")
    assert await prepare(resident, following) == following
    restarted = ContextWindow(resumed=True)
    assert "Standing context" in (await prepare(restarted, following)).text

    boundary = 9
    later = HarnessInput.of("later", "Later")
    assert "Standing context" in (await prepare(resident, later)).text
    await resident.observe(InputRejected(later.key, "retry fixture", 1), steer)
    assert "Standing context" in (await prepare(resident, later)).text


class _Turns:
    """A resumed window whose session accepts or refuses what is steered into its turn."""

    def __init__(self, refresh_at: RefreshPoint = RefreshPoint.COMPACTION) -> None:
        self.window = ContextWindow(resumed=True, refresh_at=refresh_at)
        self.steered: list[SteerCommand] = []
        self.accepts = True

    async def prepare(self, key: str) -> str:
        async def render(revision: int) -> str:
            return context_window_note("Standing context")

        async def boundary() -> int | None:
            return None

        lead = await self.window.offer(key, render, boundary=None, read_compaction=boundary)
        return lead or ""

    async def steer(self, command: SteerCommand) -> bool:
        # The lane can prepare another input while the harness answers this one.
        assert "Standing context" not in await self.prepare("meanwhile")
        self.steered.append(command)
        return self.accepts

    async def start(self, turn: str, *keys: str) -> None:
        origin = TurnOrigin.INPUT if keys else TurnOrigin.HARNESS
        await self.window.observe(TurnStarted(turn, origin, keys, 1), self.steer)
        for key in keys:
            await self.window.observe(InputInContext(key, turn, 1), self.steer)

    async def call_tool(self, turn: str, *, parent: str | None = None) -> None:
        await self.window.observe(ToolUse(turn, "tool", "Bash", {}, parent), self.steer)

    async def finish(self, turn: str) -> None:
        await self.window.observe(TurnFaulted(turn, "stopped"), self.steer)

    async def compact(self, turn: str | None) -> None:
        await self.window.observe(ContextCompacted(turn), self.steer)


async def test_an_input_the_harness_never_took_leaves_the_context_due() -> None:
    turns = _Turns()
    turns.window.compacted()
    assert "Standing context" in await turns.prepare("steer")
    assert "Standing context" not in await turns.prepare("later")
    turns.window.withdraw("steer")
    assert "Standing context" in await turns.prepare("steer")


async def test_a_refresh_is_keyed_by_the_input_that_opened_the_turn() -> None:
    turns = _Turns()
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    _ = await turns.prepare("joined")
    await turns.window.observe(InputInContext("joined", "turn", 1), turns.steer)

    await turns.compact("turn")
    (first,) = turns.steered
    assert (first.turn_id, first.generation) == ("turn", 1)
    assert first.input.key == context_window_key("opening", 1)
    await turns.window.observe(InputInContext(first.input.key, "turn", 1), turns.steer)
    assert turns.window.delivered == 1

    await turns.compact("turn")
    assert turns.steered[1].input.key == context_window_key("opening", 2)


async def test_a_turn_the_harness_began_gets_its_context_too() -> None:
    turns = _Turns()
    _ = await turns.prepare("earlier")
    await turns.start("own turn")
    await turns.compact("own turn")
    (refresh,) = turns.steered
    await turns.window.observe(InputInContext(refresh.input.key, "own turn", 1), turns.steer)
    await turns.compact("own turn")
    assert turns.steered[1].input.key == context_window_key("own turn", 2)


async def test_a_refused_refresh_leaves_the_context_to_the_next_input() -> None:
    turns = _Turns()
    turns.accepts = False
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    await turns.compact("turn")
    assert len(turns.steered) == 1
    assert "Standing context" in await turns.prepare("next")


@pytest.mark.parametrize("compacted_turn", [None, "turn"])
async def test_a_compaction_outside_a_turn_waits_for_the_next_input(
    compacted_turn: str | None,
) -> None:
    turns = _Turns()
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    await turns.finish("turn")
    await turns.compact(compacted_turn)
    assert not turns.steered
    assert "Standing context" in await turns.prepare("next")


async def test_claude_gets_its_context_at_the_first_tool_call_after_a_compaction() -> None:
    turns = _Turns(RefreshPoint.TOOL_CALL)
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    await turns.call_tool("turn")
    await turns.compact("turn")
    await turns.call_tool("turn", parent="subagent")
    assert not turns.steered
    await turns.call_tool("turn")
    await turns.call_tool("turn")
    (refresh,) = turns.steered
    assert refresh.input.key == context_window_key("opening", 1)


async def test_a_turn_that_answers_without_a_tool_call_leaves_the_context_to_the_next_input() -> (
    None
):
    turns = _Turns(RefreshPoint.TOOL_CALL)
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    await turns.compact("turn")
    await turns.finish("turn")
    assert not turns.steered
    assert "Standing context" in await turns.prepare("next")


async def test_a_refresh_that_opened_its_own_turn_does_not_name_the_next_one() -> None:
    turns = _Turns(RefreshPoint.TOOL_CALL)
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    await turns.compact("turn")
    await turns.call_tool("turn")
    await turns.finish("turn")
    (late,) = turns.steered
    await turns.start("own turn", late.input.key)
    await turns.compact("own turn")
    await turns.call_tool("own turn")
    assert turns.steered[1].input.key == context_window_key("own turn", 2)


async def test_a_harness_without_in_turn_delivery_waits_for_the_next_input() -> None:
    turns = _Turns(RefreshPoint.NEXT_INPUT)
    _ = await turns.prepare("opening")
    await turns.start("turn", "opening")
    await turns.compact("turn")
    await turns.call_tool("turn")
    assert not turns.steered
    assert "Standing context" in await turns.prepare("next")
