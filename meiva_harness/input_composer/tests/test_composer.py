from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import inbox_text
from base.agents.prompt.handoff import HandoffFacts, HumanExchange, handoff_notes
from base.agents.to_user.steps.model import EMPTY_STEPS
from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_FRAME_LIMIT,
    MAX_RESTART_LETTER_BYTES,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import (
    RestartSelf,
    SelfRestartOverlay,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.system_note import unwrap_system_note
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.input_composer.chat_inbound import build_chat_inbound

_NOW = datetime(2026, 12, 18, tzinfo=UTC)
_INPUTS = TimestampPolicy(timestamps_enabled=True, timezone="UTC", now=_NOW)


@pytest.mark.parametrize("source", ["user", "agent:3"])
def test_inbox_consumer_parity(source: str) -> None:
    item = ClaimedInbound(
        1,
        UUID(int=2),
        "Use the attached draft.",
        "chat",
        source,
        created_at=_NOW,
        attachment_notice="Attached: draft.md",
    )
    meiva_harness = build_chat_inbound(
        item, picked_up_at=_NOW, envelope_inputs=_INPUTS, expand_command=lambda value: value
    )
    external, _ = inbox_text(
        item.content, source, inputs=_INPUTS, created_at=_NOW, attachment=item.attachment_notice
    )
    assert meiva_harness.text == external


def test_new_meiva_harness_timeline_renders_the_inbox_body_without_its_timestamp() -> None:
    item = ClaimedInbound(
        1, UUID(int=2), "First line\n\nSecond line", "chat", "user", created_at=_NOW
    )
    meiva_harness = build_chat_inbound(
        item, picked_up_at=_NOW, envelope_inputs=_INPUTS, expand_command=lambda value: value
    )
    assert meiva_harness.text != item.content
    items, _ = build_timeline_items([meiva_harness], inputs=_INPUTS)
    assert items[0].payload == item.content


@pytest.mark.parametrize("with_letter", [False, True])
def test_first_input_after_switch(with_letter: bool) -> None:
    predecessor, successor = Harness.CODEX, Harness.CLAUDE_CODE
    letter = " \n\u51b3\u7b56: retain the old session.\r\n" * 650 if with_letter else None
    facts = HandoffFacts(
        predecessor,
        successor,
        "Self-initiated restart." if with_letter else "Provider quota limit.",
        EMPTY_STEPS,
        (),
        (HumanExchange(7, "x" * 601, "Public reply"),),
        2,
        letter,
    )
    notes = handoff_notes(facts, now=_NOW, inputs=_INPUTS)
    assert len(notes) == (2 if with_letter else 1)
    if letter is not None:
        assert unwrap_system_note(notes[0].text).partition("\n\n")[2] == letter
        assert letter in notes[0].text
    mechanical = notes[-1].text
    assert (
        f"Previous harness: {predecessor.value}. Current harness: {successor.value}." in mechanical
    )
    for expected in (
        facts.reason,
        "Current steps: none.",
        "Open questions: none.",
        "Public reply",
        "Unprocessed inbox: 2",
        "meiva.self.timeline",
        "x" * 600 + "…",
    ):
        assert expected in mechanical
    assert "x" * 601 not in mechanical


def test_letter_uses_a_utf8_budget_and_fits_the_sdk_frame() -> None:
    worst_case = "\0" * MAX_RESTART_LETTER_BYTES
    target = SelfRestartOverlay(harness=Harness.MEIVA, llm_model="fixture")
    request = RestartSelf(message=worst_case, config_overlay=target)
    assert len(request.model_dump_json().encode() + b"\n") <= HOST_SDK_FRAME_LIMIT
    with pytest.raises(ValidationError, match="at most 64 KiB"):
        _ = RestartSelf(message="\u754c" * MAX_RESTART_LETTER_BYTES, config_overlay=target)
