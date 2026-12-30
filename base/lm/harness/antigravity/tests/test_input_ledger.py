from __future__ import annotations

from pathlib import Path

from base.api_contracts.harness.arp.events import (
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    TextDelta,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.tests.support import sent_request, start
from base.lm.harness.antigravity.transcript.input_store import (
    load_ledger,
    text_sha256,
    unbound_inputs,
)
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock

LOGS = ".gemini/antigravity-cli/brain/conv-acp/.system_generated/logs"


async def test_equal_text_after_resume_does_not_confirm_unbound_input_on_acp_result_only(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, resume="conv-acp")
    try:
        record = harness.home / LOGS / "transcript_full.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = sent_request(record, "crashed-before-write", "answer now")

        await harness.session.deliver([HarnessInput.of("submitted", "answer now")])
        done = await harness.wait_for_type(TurnCompleted)

        assert not any(
            isinstance(e, InputInContext) and e.key == "submitted" for e in harness.events
        )
        assert any(isinstance(e, InputLost) and e.key == "submitted" for e in harness.events)
        assert not done.is_error
        assert done.usage_uncertain
        assert "".join(e.text for e in harness.events if isinstance(e, TextDelta)) == "OK"
        ledger = load_ledger(harness.home / LOGS / "meiva-inputs.jsonl")
        assert [entry.key for entry in unbound_inputs(ledger)] == ["submitted"]
    finally:
        await harness.stop()


async def test_an_input_is_ledgered_with_the_digest_of_its_joined_text_and_then_bound(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        sent = HarnessInput(
            "one", (TextBlock("look"), ImageBlock("image/png", "YQ=="), TextBlock("tail"))
        )
        await harness.session.deliver([sent])
        _ = await harness.wait_for(lambda e: isinstance(e, TurnCompleted))
        [prompt] = harness.prompts()
        assert "meiva-input" not in str(prompt)
        ledger = load_ledger(harness.home / LOGS / "meiva-inputs.jsonl")
        assert [(s.key, s.text_sha256, s.image_count) for s in ledger.sent] == [
            ("one", text_sha256("looktail"), 1)
        ]
        assert ledger.bound == {0: "one"}
    finally:
        await harness.stop()


async def test_a_provider_error_without_a_receipt_drops_the_projection_candidate(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-child",), cancel_seconds=0.2)
    try:
        await harness.session.deliver([HarnessInput.of("lost", "unwritten")])
        lost = await harness.wait_for_type(InputLost)
        assert lost.key == "lost"
        fault = await harness.wait_for_type(TurnFaulted)
        assert "provider error" in fault.error
        assert not any(isinstance(event, InputRejected) for event in harness.events)
        ledger = load_ledger(harness.home / LOGS / "meiva-inputs.jsonl")
        assert [s.key for s in ledger.sent] == ["lost"] and ledger.dropped == ("lost",)
        assert unbound_inputs(ledger) == []
    finally:
        await harness.stop()


async def test_steered_input_settles_in_context_during_running_turn_without_legacy_marker(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse)
        first_ack = await harness.wait_for_type(InputInContext, lambda e: e.key == "first")
        assert first_ack.turn_id == tool.turn_id

        await harness.session.deliver([HarnessInput.of("steer-live", "steer")])
        _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "steer-live")
        assert not any(
            isinstance(e, InputInContext) and e.key == "steer-live" for e in harness.events
        )
        assert not any(isinstance(e, TurnCompleted) for e in harness.events)

        harness.release()
        steer_ack = await harness.wait_for_type(InputInContext, lambda e: e.key == "steer-live")
        assert steer_ack.turn_id == tool.turn_id
        ledger = load_ledger(harness.home / LOGS / "meiva-inputs.jsonl")
        assert set(ledger.bound.values()) == {"first", "steer-live"}
        done = await harness.wait_for_type(TurnCompleted)
        assert done.turn_id == tool.turn_id
    finally:
        await harness.stop()


async def test_prompt_with_control_chars_stays_bound_when_cli_drops_backspace(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        raw = "rg -in 'alpha|\x08item\x08|beta'"
        clean = "rg -in 'alpha|item|beta'"
        await harness.session.deliver([HarnessInput.of("bs", raw)])
        in_context = await harness.wait_for_type(InputInContext, lambda e: e.key == "bs")
        done = await harness.wait_for_type(TurnCompleted)

        assert in_context.key == "bs"
        assert not any(isinstance(e, InputLost) and e.key == "bs" for e in harness.events)
        assert not done.is_error and not done.usage_uncertain
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [{"type": "text", "text": clean}]
        ledger = load_ledger(harness.home / LOGS / "meiva-inputs.jsonl")
        assert [(s.key, s.text_sha256, s.image_count) for s in ledger.sent] == [
            ("bs", text_sha256(clean), 0)
        ]
        assert ledger.bound == {0: "bs"}
        assert ledger.dropped == ()
    finally:
        await harness.stop()
