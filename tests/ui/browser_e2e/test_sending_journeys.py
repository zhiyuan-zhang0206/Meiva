"""What becomes of a message, from the composer to one row in the conversation.

Each failure is the host's own answer. The page may lose an answer, a quote or its stream, but
never the user's text, and it never shows a message twice.
"""

from __future__ import annotations

from playwright.sync_api import Locator, expect

from base.api_contracts.runtime.execution.idempotency import USER_SEND_OPERATION_PREFIX
from base.host.boundary.json_values import is_object_dict

from .mock_state import BUSY_AGENT_ID, BUSY_TEXT, IDLE_AGENT_ID, IDLE_TEXT
from .pages import Journey, alerts, expect_on_top

_TEXT = "Is the harbor build ready?"
_BACK = "The message is back in the box."


def _open_idle(journey: Journey) -> None:
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)


def _message(journey: Journey, text: str) -> Locator:
    """The text in the conversation, not in the composer."""
    return journey.page.get_by_role("log").get_by_text(text, exact=True)


def _expect_returned(journey: Journey, reason: str) -> None:
    """The message left the conversation, and the composer has it with the reason."""
    expect(alerts(journey.page)).to_have_text(f"{reason} {_BACK}")
    expect(journey.page.get_by_test_id("composer-input")).to_have_value(_TEXT)
    expect(_message(journey, _TEXT)).to_have_count(0)


def _expect_sent_once(journey: Journey) -> None:
    expect(_message(journey, _TEXT)).to_have_count(1)
    expect_on_top(_message(journey, _TEXT))
    expect(journey.page.get_by_test_id("composer-input")).to_have_value("")
    expect(alerts(journey.page)).to_have_count(0)


def _sent_bodies(journey: Journey) -> list[dict[str, object]]:
    assert all(agent == IDLE_AGENT_ID for agent, _ in journey.state.inbox_requests)
    return [body for _, body in journey.state.inbox_requests]


def _quote_greeting(journey: Journey) -> None:
    page = journey.page
    page.get_by_role("log").get_by_text(IDLE_TEXT, exact=True).evaluate(
        "(el) => window.getSelection().selectAllChildren(el)"
    )
    popover = page.get_by_role("button", name="Quote selection")
    expect_on_top(popover)
    journey.press(popover)
    expect_on_top(page.get_by_test_id("composer-quote"))
    expect(page.get_by_test_id("composer-quote")).to_contain_text(IDLE_TEXT)


def test_a_sent_message_is_there_once_and_stays_after_a_reload(journey: Journey) -> None:
    _open_idle(journey)
    expect(journey.page.get_by_test_id("composer-send")).to_be_disabled()
    journey.send(_TEXT)
    _expect_sent_once(journey)
    [body] = _sent_bodies(journey)
    assert body["content"] == _TEXT
    assert str(body["operation_key"]).startswith(USER_SEND_OPERATION_PREFIX)

    _ = journey.page.reload(wait_until="domcontentloaded")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    _expect_sent_once(journey)


def test_a_quoted_message_is_sent_with_its_source(journey: Journey) -> None:
    _open_idle(journey)
    _quote_greeting(journey)
    journey.send(_TEXT)
    _expect_sent_once(journey)
    expect(journey.page.get_by_test_id("composer-quote")).to_have_count(0)
    # The greeting itself, and its quote on the sent message.
    expect(_message(journey, IDLE_TEXT)).to_have_count(2)
    [body] = _sent_bodies(journey)
    quote = body["quote"]
    assert is_object_dict(quote)
    assert (quote["role"], quote["text"]) == ("assistant", IDLE_TEXT)
    assert quote["source_item_id"] == journey.state.timelines[IDLE_AGENT_ID][0]["item_id"]


def test_streaming_reply_selection_sends_and_survives_the_preview(journey: Journey) -> None:
    page, state = journey.page, journey.state
    journey.open("?agent_id=102")
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)
    draft = "Draft: use `harborctl status` before deploying."
    quoted_text = "harborctl status before deploying."
    state.show_reply_preview(BUSY_AGENT_ID, draft)

    preview = page.locator('[data-item-id^="preview:"]')
    paragraph = preview.get_by_text("Draft: use", exact=False)
    expect_on_top(paragraph)
    paragraph.evaluate("""el => {
      const range = document.createRange();
      range.setStartBefore(el.querySelector("code"));
      range.setEnd(el.lastChild, el.lastChild.length);
      const selected = window.getSelection();
      selected.removeAllRanges();
      selected.addRange(range);
    }""")
    quote_button = page.get_by_role("button", name="Quote selection")
    expect_on_top(quote_button)
    state.show_reply_preview(BUSY_AGENT_ID, f"{draft} Checks are running.")
    journey.press(quote_button)
    expect(page.get_by_test_id("composer-quote")).to_contain_text(quoted_text)
    expect(preview).to_contain_text("Checks are running.")

    journey.send(_TEXT)
    [(agent, body)] = state.inbox_requests
    assert agent == BUSY_AGENT_ID
    assert body["quote"] == {"role": "assistant", "text": "`harborctl status` before deploying."}
    expect(page.get_by_test_id("pending-quote")).to_contain_text(quoted_text)

    state.finish_turn(BUSY_AGENT_ID)
    state.say(BUSY_AGENT_ID, "Run `harborctl status` at the end of the deployment.")
    state.read_inbox(BUSY_AGENT_ID)
    expect(preview).to_have_count(0)
    quote_card = page.get_by_test_id("quote-card")
    expect(quote_card).to_contain_text(quoted_text)
    expect(quote_card.get_by_role("button", name="Jump to message", exact=False)).to_have_count(0)
    _ = page.reload(wait_until="domcontentloaded")
    expect(quote_card).to_contain_text(quoted_text)
    expect(quote_card.get_by_role("button", name="Jump to message", exact=False)).to_have_count(0)


def test_a_lost_quote_is_named_and_the_message_can_go_without_it(journey: Journey) -> None:
    page = journey.page
    journey.recorder.allow_console(r"status of 409")
    _open_idle(journey)
    _quote_greeting(journey)
    journey.state.quotes_lost = True
    journey.send(_TEXT)
    _expect_returned(journey, "Rejected: The quoted message is unavailable.")
    expect(page.get_by_test_id("composer-quote")).to_contain_text(IDLE_TEXT)

    journey.press(page.get_by_role("button", name="Remove quote"))
    journey.send()
    _expect_sent_once(journey)
    refused, sent = _sent_bodies(journey)
    assert "quote" not in sent
    # Without its quote it is another message, which the refused key must not stand for.
    assert sent["operation_key"] != refused["operation_key"]


def test_an_unreachable_host_gives_the_message_back_to_be_sent_again(journey: Journey) -> None:
    journey.recorder.allow_console(r"status of 503")
    _open_idle(journey)
    journey.state.fail_sends = "unreachable"
    journey.send(_TEXT)
    _expect_returned(journey, "The agent's machine can't be reached.")

    journey.state.fail_sends = None
    journey.send()
    _expect_sent_once(journey)
    first, second = _sent_bodies(journey)
    assert first == second


def test_a_message_whose_answer_was_lost_leaves_the_composer_when_it_shows_up(
    journey: Journey,
) -> None:
    journey.recorder.allow_console(r"status of 503")
    _open_idle(journey)
    journey.state.fail_sends = "unconfirmed"
    journey.send(_TEXT)
    _expect_returned(journey, "No answer from the agent's machine. It may have been sent.")

    journey.state.drop_streams()
    _expect_sent_once(journey)
    assert len(_sent_bodies(journey)) == 1


def test_sending_again_after_a_lost_answer_does_not_double_the_message(journey: Journey) -> None:
    journey.recorder.allow_console(r"status of 503")
    _open_idle(journey)
    journey.state.fail_sends = "unconfirmed"
    journey.send(_TEXT)
    _expect_returned(journey, "No answer from the agent's machine. It may have been sent.")

    journey.state.fail_sends = None
    journey.send()
    _expect_sent_once(journey)
    first, second = _sent_bodies(journey)
    assert first["operation_key"] == second["operation_key"]
    held = [item for item in journey.state.timelines[IDLE_AGENT_ID] if item["payload"] == _TEXT]
    assert len(held) == 1


def test_a_reconnected_stream_adds_what_was_missed_and_repeats_nothing(journey: Journey) -> None:
    state = journey.state
    _open_idle(journey)
    journey.send(_TEXT)
    _expect_sent_once(journey)

    # The answer is written while no stream is open.
    state.drop_streams()
    state.say(IDLE_AGENT_ID, "It is ready.")
    expect_on_top(_message(journey, "It is ready."))
    # The new stream is live too.
    state.say(IDLE_AGENT_ID, "Shall I deploy it?")
    expect_on_top(_message(journey, "Shall I deploy it?"))
    for text in (IDLE_TEXT, _TEXT, "It is ready.", "Shall I deploy it?"):
        expect(_message(journey, text)).to_have_count(1)

    # The second stream went on from the sent message instead of reading everything again.
    streams = [rev for agent, rev in state.stream_requests if agent == IDLE_AGENT_ID]
    assert streams[-1] == 2, streams
