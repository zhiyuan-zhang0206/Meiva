"""Acting on an Agent: stop its turn, rename it, hide it, fork it, also when the host is away.

The page shows most changes before the host has them. A change the host refuses is taken back in
front of the user, who can make it again.
"""

from __future__ import annotations

from playwright.sync_api import Locator, expect

from .mock_state import BUSY_AGENT_ID, BUSY_TEXT, FORKED_CHILD_ID, IDLE_AGENT_ID, IDLE_TEXT
from .pages import Journey, alerts, answered, expect_on_top

_UNREACHABLE = "The agent's host is temporarily unreachable."


def _open_idle(journey: Journey) -> None:
    journey.recorder.allow_console(r"status of 503")
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)


def _pick(journey: Journey, row_name: str, item: str) -> None:
    journey.press(journey.open_menu(row_name).get_by_role("menuitem", name=item, exact=True))
    expect(journey.page.get_by_role("menu")).to_have_count(0)


def _row(journey: Journey, name: str) -> Locator:
    return journey.page.get_by_role("button", name=name, exact=True)


def test_a_turn_is_stopped_on_the_second_try_and_the_agent_takes_messages_again(
    journey: Journey,
) -> None:
    page, state = journey.page, journey.state
    journey.recorder.allow_console(r"status of 503")
    journey.open("?agent_id=102")
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)
    stop = page.get_by_role("button", name="Stop current turn")
    journey.open_drawer()
    expect(_row(journey, "#102 · Busy Worker Working")).to_be_visible()
    if journey.phone:
        journey.press(page.get_by_role("button", name="Close sidebar"))

    state.fail_changes = True
    with answered(page, "/cancel"):
        journey.press(stop)
    # The Agent goes on working, so the button stays there for another try.
    expect_on_top(stop)
    expect(stop).to_be_enabled()

    state.fail_changes = False
    with answered(page, "/cancel"):
        journey.press(stop)
    expect(stop).to_have_count(0)
    turn = (BUSY_AGENT_ID, "turn-102-active")
    assert state.cancel_requests == [turn, turn]
    journey.open_drawer()
    expect(_row(journey, "#102 · Busy Worker")).to_be_visible()
    if journey.phone:
        journey.press(page.get_by_role("button", name="Close sidebar"))
    journey.send("Start over, please.")
    expect_on_top(page.get_by_role("log").get_by_text("Start over, please.", exact=True))


def test_a_draft_hides_stop_only_while_it_is_there(journey: Journey) -> None:
    page = journey.page
    journey.open("?agent_id=102")
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)
    stop = page.get_by_role("button", name="Stop current turn")
    expect_on_top(stop)
    page.get_by_test_id("composer-input").fill("One more thing")
    expect(stop).to_have_count(0)
    expect(page.get_by_role("button", name="Send message")).to_be_enabled()
    page.get_by_test_id("composer-input").fill("")
    expect_on_top(stop)
    assert journey.state.cancel_requests == []


def test_a_new_name_is_everywhere_and_a_refused_one_is_taken_back(journey: Journey) -> None:
    page, state = journey.page, journey.state
    _open_idle(journey)

    def rename(row: str, label: str) -> None:
        _pick(journey, row, "Rename")
        field = page.get_by_role("textbox", name="Rename agent")
        expect(field).to_be_focused()
        expect(field).to_have_value(row.partition(" · ")[2])
        field.fill(label)
        with answered(page, "/label"):
            field.press("Enter")

    journey.open_drawer()
    state.fail_changes = True
    rename("#101 · Idle Worker", "Harbor master")
    toast = page.get_by_text("Could not rename agent:")
    expect(toast).to_contain_text(_UNREACHABLE)
    expect_on_top(toast)
    expect_on_top(_row(journey, "#101 · Idle Worker"))

    state.fail_changes = False
    rename("#101 · Idle Worker", "Harbor master")
    expect_on_top(_row(journey, "#101 · Harbor master"))
    journey.choose_shown("#101 · Harbor master")
    journey.expect_agent("101", "Harbor master", IDLE_TEXT)

    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent("101", "Harbor master", IDLE_TEXT)
    journey.open_drawer()
    _pick(journey, "#101 · Harbor master", "Rename")
    page.get_by_role("textbox", name="Rename agent").fill("Never mind")
    page.keyboard.press("Escape")
    expect_on_top(_row(journey, "#101 · Harbor master"))
    assert state.agents[IDLE_AGENT_ID]["label"] == "Harbor master"


def test_a_hidden_agent_stays_open_and_comes_back(journey: Journey) -> None:
    page, state = journey.page, journey.state
    _open_idle(journey)
    page.get_by_test_id("composer-input").fill("Half a thought")
    journey.open_drawer()
    row = _row(journey, "#101 · Idle Worker")

    state.fail_changes = True
    with answered(page, "/view"):
        _pick(journey, "#101 · Idle Worker", "Hide")
    toast = page.get_by_text("Could not update sidebar visibility:")
    expect(toast).to_contain_text(_UNREACHABLE)
    expect_on_top(toast)
    expect_on_top(row)

    state.fail_changes = False
    with answered(page, "/view"):
        _pick(journey, "#101 · Idle Worker", "Hide")
    expect(row).to_have_count(0)
    assert state.chat_view(IDLE_AGENT_ID).hidden
    if journey.phone:
        journey.press(page.get_by_role("button", name="Close sidebar"))
    # Its conversation is still the one on screen, now the only way back to it.
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    expect(page.get_by_test_id("composer-input")).to_have_value("Half a thought")

    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    unhide = page.get_by_role("button", name="Hidden agent. Click to unhide.")
    with answered(page, "/view"):
        journey.press(unhide)
    expect(unhide).to_have_count(0)
    journey.open_drawer()
    expect_on_top(row)
    assert not state.chat_view(IDLE_AGENT_ID).hidden


def test_a_refused_fork_keeps_its_form_and_the_next_one_opens_the_new_agent(
    journey: Journey,
) -> None:
    page, state = journey.page, journey.state
    _open_idle(journey)
    page.get_by_test_id("composer-input").fill("Half a thought")
    journey.open_drawer()
    _pick(journey, "#101 · Idle Worker", "Fork")
    dialog = page.get_by_role("dialog", name="Fork #101 · Idle Worker")
    dialog.get_by_role("textbox", name="Fork label").fill("Second berth")
    dialog.get_by_role("textbox", name="Initial prompt").fill("Take the other half.")
    fork = dialog.get_by_role("button", name="Fork", exact=True)

    state.fail_changes = True
    with answered(page, "/fork"):
        journey.press(fork)
    expect(alerts(page)).to_have_text(_UNREACHABLE)
    expect_on_top(fork)
    expect(dialog.get_by_role("textbox", name="Fork label")).to_have_value("Second berth")
    expect(dialog.get_by_role("textbox", name="Initial prompt")).to_have_value(
        "Take the other half."
    )

    state.fail_changes = False
    with answered(page, "/fork"):
        journey.press(fork)
    expect(dialog).to_have_count(0)
    journey.expect_drawer_closed()
    journey.expect_agent("103", "Second berth", "Forked session: Second berth.")
    expect(page.get_by_test_id("composer-input")).to_have_value("")
    wanted = (IDLE_AGENT_ID, {"label": "Second berth", "prompt": "Take the other half."})
    assert state.fork_requests == [wanted, wanted]
    journey.send("Hello from the new berth.")
    assert [agent for agent, _ in state.inbox_requests] == [FORKED_CHILD_ID]

    # The Agent it came from is as it was, with the draft of its own.
    _ = page.go_back()
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    expect(page.get_by_test_id("composer-input")).to_have_value("Half a thought")
    expect(page.get_by_text("Hello from the new berth.", exact=True)).to_have_count(0)
    journey.choose("#103 · Second berth")
    expect_on_top(page.get_by_role("log").get_by_text("Hello from the new berth.", exact=True))
