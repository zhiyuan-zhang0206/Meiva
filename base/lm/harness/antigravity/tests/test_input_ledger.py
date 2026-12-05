from __future__ import annotations

from pathlib import Path

from base.lm.harness.antigravity.tests.support import sent_request, start
from base.lm.harness.antigravity.transcript.input_store import (
    load_ledger,
    text_sha256,
    unbound_inputs,
)
from base.lm.harness.delivery import HarnessInput, ImageBlock, Reconciliation, TextBlock
from base.lm.harness.events import (
    AssistantText,
    InputInContext,
    InputLost,
    InputRejected,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
)

LOGS = ".gemini/antigravity-cli/brain/conv-acp/.system_generated/logs"


async def test_equal_text_after_resume_confirms_only_the_input_with_an_acp_result(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, resume="conv-acp", reply_seconds=0.1)
    try:
        record = harness.home / LOGS / "transcript_full.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = sent_request(record, "crashed-before-write", "answer now")

        await harness.session.deliver([HarnessInput.of("submitted", "answer now")])
        receipt = await harness.wait_for_type(InputInContext)

        assert receipt.key == "submitted"
        assert [e.key for e in harness.events if isinstance(e, InputInContext)] == ["submitted"]
        assert await harness.session.reconcile(["crashed-before-write", "submitted"]) == {
            "crashed-before-write": Reconciliation.UNKNOWN,
            "submitted": Reconciliation.IN_CONTEXT,
        }
        done = await harness.wait_for_type(TurnCompleted)
        assert done.turn_id == receipt.turn_id and not done.is_error
        assert done.text == "" and done.usage_uncertain
        assert not any(isinstance(e, AssistantText) for e in harness.events)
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


async def test_steered_input_waits_for_its_own_result_without_legacy_marker(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for(lambda e: isinstance(e, ToolUse))
        assert not any(isinstance(event, InputInContext) for event in harness.events)

        await harness.session.deliver([HarnessInput.of("steer-live", "steer")])
        first_ack = await harness.wait_for(
            lambda e: isinstance(e, InputInContext) and e.key == "first"
        )
        assert first_ack.turn_id == tool.turn_id
        assert [e.key for e in harness.events if isinstance(e, InputInContext)] == ["first"]
        assert not any(isinstance(e, TurnCompleted) for e in harness.events)
        ledger = load_ledger(harness.home / LOGS / "meiva-inputs.jsonl")
        assert set(ledger.bound.values()) == {"first", "steer-live"}

        harness.release()
        steer_ack = await harness.wait_for(
            lambda e: isinstance(e, InputInContext) and e.key == "steer-live"
        )
        done = await harness.wait_for(lambda e: isinstance(e, TurnCompleted))
        assert done.turn_id == tool.turn_id == steer_ack.turn_id
    finally:
        await harness.stop()
