"""Journeys whose breakage strands the user, each on a desktop window and on a phone.

Waiting is on states, never on durations: the server holds images until the test releases them,
and the session clock is moved ahead instead of slept through.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass

import pytest
from playwright.sync_api import Browser, FloatRect, Locator, Page, expect
from pydantic import TypeAdapter

from base.api_contracts.conversation.ask import QuestionResult
from base.api_contracts.harness.values import (
    ChoiceQuestion,
    QuestionAnswer,
    QuestionOption,
    QuestionType,
    TextQuestion,
)
from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.session import SESSION_IDLE_TTL_S

from .mock_state import (
    BUSY_AGENT_ID,
    CHART_PNG_SIZE,
    DIAGRAM_SVG_SIZE,
    IDLE_AGENT_ID,
    MEDIA_ANCHOR_TEXT,
    SAMPLE_ATTACHMENT_NAME,
    SAMPLE_ATTACHMENT_SIZE,
    UNREAD_AGENT_ID,
    MockClusterState,
)
from .pages import DESKTOP, MOBILE, ErrorRecorder, recorded_page
from .server import LOGIN_PASSWORD, BrowserE2EHarness

_IDLE_TEXT = "Ready for quoting checks."
_BUSY_TEXT = "Currently running a turn."
_UNREAD_TEXT = "Finished while you were away."
_PIXEL = 0.5
_BOXES = TypeAdapter(list[dict[str, float]])


@dataclass(frozen=True, slots=True)
class Journey:
    """One user at one screen."""

    page: Page
    state: MockClusterState
    origin: str
    recorder: ErrorRecorder
    phone: bool

    def open(self, query: str) -> None:
        _ = self.page.goto(f"{self.origin}/{query}", wait_until="domcontentloaded")

    def press(self, target: Locator) -> None:
        if self.phone:
            target.tap()
        else:
            target.click()

    def expect_agent(self, alias: str, label: str, message: str) -> None:
        """The address, the bar and the messages all name one Agent, and nothing covers them."""
        expect(self.page).to_have_url(f"{self.origin}/?agent_id={alias}", timeout=15_000)
        expect(self.page.locator("header").get_by_text(label)).to_be_visible(timeout=10_000)
        _expect_on_top(self.page.get_by_text(message, exact=True))
        _expect_on_top(self.page.get_by_test_id("composer-input"))


@pytest.fixture(params=["desktop", "phone"])
def journey(
    request: pytest.FixtureRequest, e2e_harness: BrowserE2EHarness, chromium_browser: Browser
) -> Generator[Journey]:
    phone = object_of(getattr, request, "param") == "phone"
    e2e_harness.state.reset()
    viewport = MOBILE if phone else DESKTOP
    with recorded_page(chromium_browser, viewport, touch=phone) as (page, recorder):
        yield Journey(page, e2e_harness.state, e2e_harness.origin, recorder, phone)
        # A held image would keep its request open past the page.
        e2e_harness.state.media_held = False


def _expect_on_top(target: Locator) -> None:
    """Visible to the user: in the viewport and not under a drawer, sheet or bar."""
    expect(target).to_be_in_viewport(timeout=10_000)
    target.evaluate(
        """async (el) => {
            const deadline = performance.now() + 5000;
            for (;;) {
                const box = el.getBoundingClientRect();
                const top = document.elementFromPoint(
                    box.left + box.width / 2, box.top + box.height / 2);
                if (top && (el.contains(top) || top.contains(el))) return;
                if (performance.now() > deadline) {
                    throw new Error(`Covered by ${top ? top.outerHTML.slice(0, 200) : "nothing"}`);
                }
                await new Promise(requestAnimationFrame);
            }
        }"""
    )


def _alerts(page: Page) -> Locator:
    """Next's own, always empty, route announcer is an alert too."""
    return page.locator('[role="alert"]:not(#__next-route-announcer__)')


# --- Images -----------------------------------------------------------------------------------


def _image_slots(page: Page) -> list[dict[str, float]]:
    """The boxes of the Markdown chart and diagram, the upload, and the text below them."""
    return _BOXES.validate_python(
        object_of(
            page.evaluate,
            """([anchorText, uploadName]) => {
                // An SVG's slot goes by another name until its image is there.
                const markdown = [...document.querySelectorAll(
                    '[data-testid="timeline-image-slot"], [data-testid="svg-image-loading"]')];
                const upload = document.querySelector(
                    `[data-testid="attachment-loading"][aria-label="${uploadName}"],` +
                    '[data-testid="attach-thumbnail"]');
                const anchor = [...document.querySelectorAll("p")]
                    .find((p) => p.textContent.trim() === anchorText);
                return [...markdown, upload, anchor].map((el) => {
                    const { x, y, width, height } = el.getBoundingClientRect();
                    return { x, y, width, height };
                });
            }""",
            [MEDIA_ANCHOR_TEXT, SAMPLE_ATTACHMENT_NAME],
        )
    )


def _loading_marks(page: Page) -> Locator:
    return page.locator(
        '[data-testid="timeline-image-placeholder"], [data-testid="svg-image-loading"], '
        + '[data-testid="attachment-loading"]'
    )


def test_images_load_into_their_reserved_slots_without_moving_anything(journey: Journey) -> None:
    page, state = journey.page, journey.state
    state.media_held = True
    _ = state.seed_media_timeline()
    journey.open("?agent_id=101")
    expect(page.get_by_text(MEDIA_ANCHOR_TEXT, exact=True)).to_be_visible(timeout=15_000)
    expect(_loading_marks(page)).to_have_count(3, timeout=10_000)

    reserved = _image_slots(page)
    sizes = [CHART_PNG_SIZE, DIAGRAM_SVG_SIZE, SAMPLE_ATTACHMENT_SIZE]
    for box, (width, height) in zip(reserved, sizes, strict=False):
        assert box["width"] > 100, reserved
        assert box["width"] / box["height"] == pytest.approx(width / height, rel=0.02), reserved

    # The browser itself reports every frame in which something moved.
    page.evaluate(
        """() => {
            window.__shifts = [];
            new PerformanceObserver((list) => {
                for (const entry of list.getEntries()) window.__shifts.push(entry.value);
            }).observe({ type: "layout-shift" });
        }"""
    )
    state.media_held = False
    expect(_loading_marks(page)).to_have_count(0, timeout=10_000)
    _ = page.wait_for_function(
        """() => {
            const images = [...document.querySelectorAll("img")];
            return images.length === 3 && images.every((i) => i.complete && i.naturalWidth > 0);
        }"""
    )
    page.evaluate("() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")

    for before, after in zip(reserved, _image_slots(page), strict=True):
        assert after == pytest.approx(before, abs=_PIXEL), (before, after)
    assert page.evaluate("() => window.__shifts") == []


def _expect_size(image: Locator, width: float, height: float) -> None:
    """Wait out the zoom transition; the size it ends on has to be this one."""
    image.evaluate(
        """async (el, [width, height]) => {
            const deadline = performance.now() + 5000;
            for (;;) {
                const box = el.getBoundingClientRect();
                const still = el.getAnimations().length === 0;
                if (still && Math.abs(box.width - width) < 1 && Math.abs(box.height - height) < 1) {
                    return;
                }
                if (performance.now() > deadline) {
                    throw new Error(`Expected ${width}x${height}, got ${box.width}x${box.height}`);
                }
                await new Promise(requestAnimationFrame);
            }
        }""",
        [width, height],
    )


def _centre(box: FloatRect | None) -> tuple[float, float]:
    assert box is not None
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


@pytest.mark.parametrize("name", ["Sample chart", SAMPLE_ATTACHMENT_NAME])
def test_lightbox_switches_between_fit_and_detail_and_returns(journey: Journey, name: str) -> None:
    page = journey.page
    _ = journey.state.seed_media_timeline()
    journey.open("?agent_id=101")
    expect(_loading_marks(page)).to_have_count(0, timeout=15_000)
    inline = page.get_by_role("img", name=name)
    inline.scroll_into_view_if_needed()
    before = inline.bounding_box()
    journey.press(inline)

    lightbox = page.get_by_role("dialog", name=name)
    image = lightbox.get_by_role("img", name=name)
    # Fit fills the screen up to twice the bitmap's own pixels. Detail doubles that, or goes to the
    # bitmap's actual pixels when they are more: the 800px upload on a 390px phone.
    natural, screen = (
        (CHART_PNG_SIZE if name == "Sample chart" else SAMPLE_ATTACHMENT_SIZE),
        page.viewport_size,
    )
    assert screen is not None
    fit_scale = min(screen["width"] / natural[0], screen["height"] / natural[1], 2.0)
    detail_scale = max(2 * fit_scale, 1.0)
    _expect_size(image, natural[0] * fit_scale, natural[1] * fit_scale)
    assert _centre(image.bounding_box()) == pytest.approx(
        (screen["width"] / 2, screen["height"] / 2), abs=1
    )

    journey.press(image)
    _expect_size(image, natural[0] * detail_scale, natural[1] * detail_scale)
    journey.press(image)
    _expect_size(image, natural[0] * fit_scale, natural[1] * fit_scale)

    journey.press(page.get_by_test_id("image-lightbox-close"))
    expect(lightbox).to_have_count(0)
    assert inline.bounding_box() == pytest.approx(before, abs=_PIXEL)
    _expect_on_top(page.get_by_test_id("composer-input"))


# --- Switching Agents -------------------------------------------------------------------------


def _expect_drawer_closed(journey: Journey) -> None:
    if journey.phone:
        expect(journey.page.get_by_role("button", name="Close sidebar")).to_have_count(0)


def _choose(journey: Journey, row_name: str) -> None:
    row = journey.page.get_by_role("button", name=row_name)
    if journey.phone:
        expect(row).to_have_count(0)
        journey.press(journey.page.get_by_role("button", name="Open sidebar"))
        expect(journey.page.get_by_role("button", name="Close sidebar")).to_be_visible()
    _expect_on_top(row)
    journey.press(row)
    _expect_drawer_closed(journey)


def test_choosing_an_agent_shows_its_conversation(journey: Journey) -> None:
    page, state = journey.page, journey.state
    state.seed_unread_agent()
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", _IDLE_TEXT)
    if journey.phone:
        waiting = page.get_by_role("button", name="Open sidebar, 1 agent waiting for you")
        expect(waiting).to_be_visible()

    _choose(journey, "#105 · Unread Worker")
    journey.expect_agent("105", "Unread Worker", _UNREAD_TEXT)
    # Reading it takes the mark away, on the row and on the phone's button.
    expect(page.get_by_test_id("sidebar-waiting-count")).to_have_count(0)
    expect(page.get_by_role("img", name="Unread message")).to_have_count(0)
    assert not state.chat_view(UNREAD_AGENT_ID).unread

    _choose(journey, "#102 · Busy Worker")
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)
    expect(page.get_by_role("button", name="Stop")).to_be_visible()

    _choose(journey, "#101 · Idle Worker")
    journey.expect_agent("101", "Idle Worker", _IDLE_TEXT)
    expect(page.get_by_role("button", name="Stop")).to_have_count(0)


def test_a_link_to_an_agent_opens_its_conversation_and_not_the_drawer(journey: Journey) -> None:
    journey.open("?agent_id=102")
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)
    _expect_drawer_closed(journey)
    journey.open(f"?agent_id={IDLE_AGENT_ID}")
    journey.expect_agent(IDLE_AGENT_ID, "Idle Worker", _IDLE_TEXT)
    _expect_drawer_closed(journey)


def test_back_shows_the_previous_agent_even_from_the_open_drawer(journey: Journey) -> None:
    page = journey.page
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", _IDLE_TEXT)
    _choose(journey, "#102 · Busy Worker")
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)
    if journey.phone:
        journey.press(page.get_by_role("button", name="Open sidebar"))
        expect(page.get_by_role("button", name="Close sidebar")).to_be_visible()
    _ = page.go_back()
    journey.expect_agent("101", "Idle Worker", _IDLE_TEXT)
    _expect_drawer_closed(journey)


# --- Questions --------------------------------------------------------------------------------

_DEPLOY = ChoiceQuestion(
    type=QuestionType.SINGLE_SELECT,
    options=[
        QuestionOption(id="now", label="Deploy now"),
        QuestionOption(id="wait", label="Wait for the review", description="Safer"),
    ],
)
_NOTE = "Review ends at noon."
_ANSWERED = [QuestionResult(id=11, answer=QuestionAnswer(option_ids=["wait"], comment=_NOTE))]


def _open_deploy_question(journey: Journey) -> Locator:
    journey.state.ask(IDLE_AGENT_ID, 11, "When should this deploy?", _DEPLOY)
    journey.open("?agent_id=101")
    card = journey.page.get_by_role("article", name="When should this deploy?")
    _expect_on_top(card.get_by_role("radio", name="Wait for the review"))
    return card


def _choose_waiting(journey: Journey, card: Locator) -> None:
    expect(card.get_by_role("radio", checked=True)).to_have_count(0)
    journey.press(card.get_by_role("radio", name="Deploy now"))
    journey.press(card.get_by_role("radio", name="Wait for the review"))
    expect(card.get_by_role("radio", checked=True)).to_have_count(1)
    card.get_by_role("textbox", name="Note (optional)").fill(_NOTE)


def _expect_draft_kept(card: Locator) -> None:
    expect(card.get_by_role("radio", name="Wait for the review")).to_be_checked()
    expect(card.get_by_role("textbox", name="Note (optional)")).to_have_value(_NOTE)


def _expect_answered(journey: Journey) -> None:
    page = journey.page
    expect(page.get_by_test_id("composer-dock")).to_have_count(0)
    expect(page.get_by_role("article", name="When should this deploy?")).to_have_count(0)
    expect(_alerts(page)).to_have_count(0)
    # The mark of an open question is gone from the row, or from the phone's sidebar button.
    expect(page.get_by_test_id("attention-question")).to_have_count(0)
    expect(page.get_by_test_id("sidebar-waiting-count")).to_have_count(0)
    _expect_on_top(page.get_by_test_id("composer-input"))


def test_answering_questions_settles_them_all(journey: Journey) -> None:
    page, state = journey.page, journey.state
    card = _open_deploy_question(journey)
    state.ask(
        IDLE_AGENT_ID,
        12,
        "What should the release be called?",
        TextQuestion(type=QuestionType.TEXT),
    )
    _ = page.reload(wait_until="domcontentloaded")
    _choose_waiting(journey, card)

    submit = page.get_by_role("button", name="Submit")
    expect(submit).to_be_disabled()
    journey.press(page.get_by_role("button", name="Next question"))
    page.get_by_role("textbox", name="Your answer").fill("Harbor")
    # Going back and forth keeps both drafts.
    journey.press(page.get_by_role("button", name="Previous question"))
    _expect_draft_kept(card)
    journey.press(page.get_by_role("button", name="Next question"))
    expect(page.get_by_role("textbox", name="Your answer")).to_have_value("Harbor")
    journey.press(submit)

    _expect_answered(journey)
    [(agent, _, body)] = state.answer_requests
    assert agent == IDLE_AGENT_ID
    assert body.expected_ids == [11, 12]
    assert body.results == [*_ANSWERED, QuestionResult(id=12, answer=QuestionAnswer(text="Harbor"))]
    # The conversation keeps the reply, folded away with the rest of what the Agent was told.
    journey.press(page.get_by_role("button", name="Context"))
    journey.press(page.get_by_role("button", name="Question answer"))
    expect(page.get_by_text("Harbor")).to_be_visible()

    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent("101", "Idle Worker", _IDLE_TEXT)
    _expect_answered(journey)


def test_a_failed_answer_keeps_the_draft_and_is_sent_again_as_the_same_one(
    journey: Journey,
) -> None:
    page, state = journey.page, journey.state
    journey.recorder.allow_console(r"status of 503")
    card = _open_deploy_question(journey)
    _choose_waiting(journey, card)
    state.fail_answers = True
    submit = page.get_by_role("button", name="Submit")
    journey.press(submit)
    expect(_alerts(page)).to_contain_text("Submit failed")
    _expect_draft_kept(card)

    state.fail_answers = False
    journey.press(submit)
    _expect_answered(journey)
    first, second = state.answer_requests
    assert first == second
    assert second[2].results == _ANSWERED


def test_an_answer_to_a_changed_set_is_reviewed_before_it_counts(journey: Journey) -> None:
    page, state = journey.page, journey.state
    journey.recorder.allow_console(r"status of 409")
    card = _open_deploy_question(journey)
    _choose_waiting(journey, card)
    state.ask(IDLE_AGENT_ID, 12, "Who announces it?", TextQuestion(type=QuestionType.TEXT))
    submit = page.get_by_role("button", name="Submit")
    journey.press(submit)
    expect(page.get_by_text("The questions changed. Review them and submit again.")).to_be_visible()
    expect(_alerts(page)).to_have_count(0)
    _expect_draft_kept(card)
    assert [question.id for question in state.open_questions[IDLE_AGENT_ID]] == [11, 12]

    journey.press(page.get_by_role("button", name="Next question"))
    journey.press(submit)
    _expect_answered(journey)
    assert state.answer_requests[-1][2].results == [*_ANSWERED, QuestionResult(id=12)]


# --- Signing in -------------------------------------------------------------------------------


def _expect_login_page(journey: Journey, agent: str) -> None:
    page = journey.page
    expect(page).to_have_url(f"{journey.origin}/login?agent_id={agent}", timeout=15_000)
    expect(page.get_by_label("Password")).to_be_visible()
    for private in (_IDLE_TEXT, _BUSY_TEXT, "Idle Worker", "Busy Worker"):
        expect(page.get_by_text(private)).to_have_count(0)
    expect(page.get_by_test_id("composer-input")).to_have_count(0)


def _sign_in(journey: Journey, password: str) -> None:
    journey.page.get_by_label("Password").fill(password)
    journey.press(journey.page.get_by_role("button", name="Sign in"))


def test_signing_in_opens_the_linked_agent(journey: Journey) -> None:
    page, state = journey.page, journey.state
    state.sign_in_required = True
    journey.recorder.allow_console(r"status of 401")
    journey.open("?agent_id=102")
    _expect_login_page(journey, "102")
    # The refused page asked for nothing: no list was read and no stream opened.
    assert state.api_agents_calls == 0
    assert not state.roster_subscribers

    _sign_in(journey, "not the password")
    expect(_alerts(page)).to_have_text("Invalid password")
    _expect_login_page(journey, "102")

    _sign_in(journey, LOGIN_PASSWORD)
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)
    [cookie] = page.context.cookies(f"{journey.origin}/api/agents")
    assert cookie.get("httpOnly") is True
    assert cookie.get("sameSite") == "Strict"
    assert LOGIN_PASSWORD not in cookie.get("value", "")

    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)


def test_an_expired_session_signs_in_again_and_returns_to_the_same_agent(journey: Journey) -> None:
    page, state = journey.page, journey.state
    state.sign_in_required = True
    journey.recorder.allow_console(r"status of 401")
    journey.open("?agent_id=101")
    _expect_login_page(journey, "101")
    _sign_in(journey, LOGIN_PASSWORD)
    journey.expect_agent("101", "Idle Worker", _IDLE_TEXT)
    _choose(journey, "#102 · Busy Worker")
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)

    state.clock_offset_s = SESSION_IDLE_TTL_S + 60
    page.get_by_test_id("composer-input").fill("Are you done?")
    page.get_by_test_id("composer-input").press("Enter")
    _expect_login_page(journey, "102")
    assert state.inbox_requests == []

    _sign_in(journey, LOGIN_PASSWORD)
    journey.expect_agent("102", "Busy Worker", _BUSY_TEXT)
    # The new session is a working one: the message now goes out.
    page.get_by_test_id("composer-input").fill("Are you done?")
    journey.press(page.get_by_test_id("composer-send"))
    _expect_on_top(page.get_by_text("Are you done?", exact=True))
    [(agent, body)] = state.inbox_requests
    assert (agent, body["content"]) == (BUSY_AGENT_ID, "Are you done?")
