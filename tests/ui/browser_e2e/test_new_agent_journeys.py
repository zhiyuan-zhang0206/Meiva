"""Creating an Agent: the form, its failures, and where the user stands afterwards."""

from __future__ import annotations

from playwright.sync_api import Locator, expect

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.create_agent import CreateAgentSubmission

from .mock_state import BUSY_TEXT, CREATED_AGENT_ID, IDLE_TEXT, NODE_ID
from .new_agent_options import OFFLINE_NODE
from .pages import Journey, alerts, expect_on_top


def _start(journey: Journey) -> None:
    journey.open_drawer()
    journey.press(journey.page.get_by_role("button", name="New agent"))
    _expect_form(journey)


def _expect_form(journey: Journey) -> None:
    page = journey.page
    expect(page).to_have_url(f"{journey.origin}/?new=1")
    expect(page.locator("header").get_by_text("New Agent", exact=True)).to_be_visible()
    journey.expect_drawer_closed()
    expect_on_top(page.get_by_label("Label"))
    expect(page.get_by_test_id("composer-input")).to_have_count(0)


def _choice(journey: Journey, group: str, name: str) -> Locator:
    return journey.page.get_by_role("group", name=group).get_by_role("button", name=name)


def _expect_chosen(journey: Journey, **choices: str) -> None:
    for group, name in choices.items():
        chosen = journey.page.get_by_role("group", name=group.capitalize()).get_by_role(
            "button", pressed=True
        )
        expect(chosen).to_have_text(name)


def _expect_created(journey: Journey) -> None:
    page = journey.page
    expect(page).to_have_url(f"{journey.origin}/?agent_id={CREATED_AGENT_ID}")
    expect(page.locator("header").get_by_text("Harbor pilot")).to_be_visible()
    journey.expect_drawer_closed()
    expect(page.get_by_test_id("new-agent-view")).to_have_count(0)
    expect(page.get_by_text("This conversation is unavailable.")).to_have_count(0)
    expect_on_top(page.get_by_test_id("composer-input"))


def test_a_refused_agent_keeps_the_form_and_is_created_on_the_next_try(journey: Journey) -> None:
    page, state = journey.page, journey.state
    journey.recorder.allow_console(r"status of 503")
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    _start(journey)
    _expect_chosen(journey, machine=NODE_ID, harness="Codex", model="GPT 5.4", effort="High")
    expect(_choice(journey, "Machine", OFFLINE_NODE)).to_be_disabled()
    expect(_choice(journey, "Harness", "Antigravity")).to_be_disabled()

    # The effort stays as long as the model has it; otherwise the model's default applies.
    journey.press(_choice(journey, "Harness", "Claude Code"))
    _expect_chosen(journey, model="Claude Sonnet 4.6", effort="High")
    journey.press(_choice(journey, "Model", "Claude Haiku 4.5"))
    expect(page.get_by_text("Not configurable")).to_be_visible()
    journey.press(_choice(journey, "Model", "Claude Sonnet 4.6"))
    _expect_chosen(journey, model="Claude Sonnet 4.6", effort="Medium")
    journey.press(_choice(journey, "Effort", "Low"))

    create = page.get_by_role("button", name="Create")
    page.get_by_label("Label").fill("x" * 257)
    expect(alerts(page)).to_be_visible()
    expect(create).to_be_disabled()
    page.get_by_label("Label").fill("Harbor pilot")
    expect(alerts(page)).to_have_count(0)

    state.create_failure = "Codex could not start on this machine."
    journey.press(create)
    expect(alerts(page)).to_have_text(state.create_failure)
    _expect_form(journey)
    _expect_chosen(journey, harness="Claude Code", model="Claude Sonnet 4.6", effort="Low")
    expect(page.get_by_label("Label")).to_have_value("Harbor pilot")

    state.create_failure = None
    journey.press(create)
    _expect_created(journey)
    wanted = CreateAgentSubmission(
        machine=NODE_ID,
        harness=Harness.CLAUDE_CODE,
        model="claude-sonnet-4-6",
        reasoning_effort="low",
        label="Harbor pilot",
    )
    assert state.create_requests == [wanted, wanted]

    # It is an Agent like the others: in the list, and ready to be written to.
    page.get_by_test_id("composer-input").fill("Welcome aboard.")
    journey.press(page.get_by_test_id("composer-send"))
    expect_on_top(page.get_by_role("log").get_by_text("Welcome aboard.", exact=True))
    [(agent, _)] = state.inbox_requests
    assert agent == CREATED_AGENT_ID
    journey.choose("#101 · Idle Worker")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    journey.choose("#106 · Harbor pilot")
    expect_on_top(page.get_by_role("log").get_by_text("Welcome aboard.", exact=True))


def test_back_and_forward_pass_through_the_form_and_the_conversations(journey: Journey) -> None:
    page = journey.page
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    _start(journey)
    journey.choose("#102 · Busy Worker")
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)

    _ = page.go_back()
    _expect_form(journey)
    _ = page.go_back()
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    _ = page.go_forward()
    _expect_form(journey)
    _ = page.go_forward()
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)

    _ = page.go_back()
    _expect_form(journey)
    _ = page.reload(wait_until="domcontentloaded")
    _expect_form(journey)
    assert journey.state.create_requests == []
