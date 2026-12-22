from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import inbox_text, text_input
from base.agents.prompt.handoff import HandoffFacts, HumanExchange, handoff_notes
from base.agents.prompt.note_text import RuntimeSelection
from base.agents.prompt.profile import INPUT_PROFILES
from base.agents.prompt.recall.skill_questions import RecallCandidate
from base.agents.to_user.steps.model import EMPTY_STEPS, AgentStep, AgentSteps
from base.api_contracts.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.lm.provider_keys import ProviderKeys
from base.lm.system_note import unwrap_system_note
from meiva.support.host_sdk import (
    HOST_SDK_FRAME_LIMIT,
    MAX_RESTART_LETTER_BYTES,
    RestartSelf,
    SelfRestartOverlay,
)
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.input_composer.chat_inbound import build_chat_inbound
from meiva_harness.input_composer.recall.skill_recall import render_note
from meiva_harness.input_composer.reply_visibility import reply_visibility_note
from meiva_harness.input_composer.startup import ComposerSettings, external_startup
from meiva_harness.lm.providers.registry import build_model_catalog

_NOW = datetime(2026, 12, 18, tzinfo=UTC)
_INPUTS = TimestampPolicy(timestamps_enabled=True, timezone="UTC", now=_NOW)


@pytest.mark.parametrize("source", ["user", "reply", "agent:3", "schedule:4", "system:restart"])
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
    assert text_input((), external) == meiva_harness.text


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


@pytest.mark.parametrize("harness", list(Harness))
def test_startup_skill_and_visibility_blocks(tmp_path: Path, harness: Harness) -> None:
    skill_home = tmp_path / "skills" / "proof"
    skill_home.mkdir(parents=True)
    _ = (skill_home / "SKILL.md").write_text(
        "---\nname: proof\ndescription: Check delivery\n---\n# Preloaded proof\n"
    )
    workspace = tmp_path / "workspace"
    project_skill = workspace / ".agents" / "skills" / "local-proof"
    project_skill.mkdir(parents=True)
    (workspace / ".git").mkdir()
    _ = (workspace / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    _ = (project_skill / "SKILL.md").write_text(
        "---\nname: local-proof\ndescription: Inspect local outputs\n---\n# Local proof\n"
    )
    environ = {"HOME": str(tmp_path)}
    slices = AgentSlices.resolve(
        {"llm_model": "fixture", "skills_to_expand_at_start": ["proof"]},
    )
    startup = external_startup(
        agent=UUID("0190a000-0000-7534-8eae-7dfa6cd76d7e"),
        alias=None,
        label="delivery",
        machine="test",
        runtime=RuntimeSelection(harness.value, "fixture"),
        workspace=workspace,
        home=tmp_path,
        environ=environ,
        settings=ComposerSettings(slices, build_model_catalog(home=tmp_path), ProviderKeys({})),
        now=_NOW,
        inputs=_INPUTS,
    )
    framing = INPUT_PROFILES[harness]
    recall = render_note(
        [RecallCandidate("match", "Match the request", "match", "match/SKILL.md")],
        created_at=_NOW,
        inputs=_INPUTS,
        profile=framing,
    )
    blocks = "\n".join(
        [
            *(
                str(note.content)
                for note in (*startup, recall, reply_visibility_note(_NOW, inputs=_INPUTS))
            ),
            "Hello",
        ]
    )
    for expected in (
        "Responding to the user",
        "Conversation timezone",
        "Your Agent ID",
        "# Preloaded proof",
        "Inspect local outputs",
        "Match the request",
        framing.file_tool,
        "Reply visibility correction",
    ):
        assert expected in blocks


@pytest.mark.parametrize("successor", list(Harness))
@pytest.mark.parametrize("with_letter", [False, True])
def test_first_input_after_switch(successor: Harness, with_letter: bool) -> None:
    predecessor = Harness.CODEX if successor is Harness.CLAUDE_CODE else Harness.CLAUDE_CODE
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
        assert letter in text_input(notes, "Continue")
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


def test_handoff_note_includes_the_steps_goal_and_items() -> None:
    facts = HandoffFacts(
        Harness.CLAUDE_CODE,
        Harness.CODEX,
        "Provider quota limit.",
        AgentSteps(
            goal="Ship the steps goal change",
            steps=(
                AgentStep(
                    title="Waiting for review sign-off",
                    status="in_progress",
                    status_changed_at=_NOW,
                ),
            ),
            updated_at=_NOW,
        ),
        (),
        (),
        0,
    )
    mechanical = handoff_notes(facts, now=_NOW, inputs=_INPUTS)[-1].text
    assert "Ship the steps goal change" in mechanical
    assert "[~] (in_progress) Waiting for review sign-off" in mechanical
