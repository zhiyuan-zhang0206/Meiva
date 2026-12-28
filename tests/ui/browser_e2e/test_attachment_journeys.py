"""Files on their way to an Agent: chosen, uploaded, sent, and read back from the host."""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import FilePayload, Locator, expect
from pydantic import TypeAdapter

from .fixture_files import make_solid_png
from .mock_state import BUSY_TEXT, IDLE_AGENT_ID, IDLE_TEXT
from .pages import Journey, alerts, answered, expect_on_top

_IMAGE: FilePayload = {
    "name": "berth.png",
    "mimeType": "image/png",
    "buffer": make_solid_png(300, 200, (13, 148, 136)),
}
# Longer than one part of an upload.
_LOG: FilePayload = {
    "name": "harbor.log",
    "mimeType": "text/plain",
    "buffer": b"".join(b"%06d crate loaded\n" % number for number in range(20_000)),
}
_TEXT = "Here is berth four."
_SENT_IDS: TypeAdapter[list[list[str] | None]] = TypeAdapter(list[list[str] | None])


def _open_idle(journey: Journey) -> None:
    journey.recorder.allow_console(r"status of 503")
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)


def _attach(journey: Journey, *files: FilePayload) -> None:
    with journey.page.expect_file_chooser() as chooser:
        journey.press(journey.page.get_by_role("button", name="Upload file"))
    chooser.value.set_files(list(files))


def _cards(journey: Journey, status: str) -> Locator:
    return journey.page.locator(f'[data-testid="composer-attachment-card"][data-status="{status}"]')


def _expect_strip_empty(journey: Journey) -> None:
    expect(journey.page.get_by_test_id("composer-attachments")).to_have_count(0)


def _sent_ids(journey: Journey) -> list[list[str] | None]:
    assert all(agent == IDLE_AGENT_ID for agent, _ in journey.state.inbox_requests)
    return _SENT_IDS.validate_python(
        [body.get("attachment_ids") for _, body in journey.state.inbox_requests]
    )


def _expect_image(journey: Journey) -> None:
    """The bytes are there, not only a frame for them."""
    image = journey.page.get_by_role("log").get_by_role("img", name="berth.png")
    expect(image).to_have_js_property("naturalWidth", 300)
    expect_on_top(image)


def test_files_that_failed_are_retried_sent_and_read_back(journey: Journey, tmp_path: Path) -> None:
    page, store = journey.page, journey.state.attachments
    _open_idle(journey)
    store.fail_uploads = True
    extra: FilePayload = {**_LOG, "name": "wrong.log"}
    _attach(journey, _IMAGE, _LOG, extra)
    expect(_cards(journey, "error")).to_have_count(3)
    page.get_by_test_id("composer-input").fill(_TEXT)
    # Nothing goes out without its files.
    expect(page.get_by_test_id("composer-send")).to_be_disabled()

    store.fail_uploads = False
    for name in ("berth.png", "harbor.log", "wrong.log"):
        journey.press(page.get_by_role("button", name=f"Retry {name}"))
    expect(_cards(journey, "ready")).to_have_count(3)
    with answered(page, "/discard"):
        journey.press(page.get_by_role("button", name="Remove wrong.log"))
    expect(_cards(journey, "ready")).to_have_count(2)
    journey.send()
    _expect_strip_empty(journey)
    [ids] = _sent_ids(journey)
    assert ids is not None and len(ids) == 2 and not set(ids) & set(store.discarded)
    _expect_image(journey)
    expect(page.get_by_role("log").get_by_text(_TEXT, exact=True)).to_have_count(1)

    # After a reload the page has nothing of its own: the host answers for both.
    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    _expect_image(journey)
    with page.expect_download() as download:
        journey.press(page.get_by_role("log").get_by_role("button", name="harbor.log"))
    saved = tmp_path / "harbor.log"
    download.value.save_as(saved)
    assert saved.read_bytes() == _LOG["buffer"]


def test_a_message_waits_for_its_files_and_goes_ahead_of_later_ones(journey: Journey) -> None:
    page, store = journey.page, journey.state.attachments
    log = page.get_by_role("log")
    _open_idle(journey)
    store.uploads_held = True
    _attach(journey, _IMAGE)
    expect(_cards(journey, "uploading")).to_have_count(1)
    send = page.get_by_test_id("composer-send")
    for text in (_TEXT, "Then berth five."):
        page.get_by_test_id("composer-input").fill(text)
        journey.press(send)
        expect(log.get_by_text(text, exact=True)).to_have_count(1)
        expect(page.get_by_test_id("composer-input")).to_have_value("")
    _expect_strip_empty(journey)
    expect(log.get_by_label("Uploading berth.png")).to_be_visible()
    assert journey.state.inbox_requests == []

    with page.expect_response(
        lambda response: (
            response.url.partition("?")[0].endswith("/inbox")
            and "Then berth five." in (response.request.post_data or "")
        )
    ):
        store.uploads_held = False
    first, second = [body["content"] for _, body in journey.state.inbox_requests]
    assert (first, second) == (_TEXT, "Then berth five.")
    ids, none = _sent_ids(journey)
    assert ids is not None and len(ids) == 1 and none is None
    expect(log.get_by_label("Uploading berth.png")).to_have_count(0)
    _expect_image(journey)


def test_a_message_whose_file_did_not_arrive_comes_back_whole(journey: Journey) -> None:
    page, store = journey.page, journey.state.attachments
    log = page.get_by_role("log")
    _open_idle(journey)
    store.uploads_held = True
    _attach(journey, _IMAGE)
    page.get_by_test_id("composer-input").fill(_TEXT)
    journey.press(page.get_by_test_id("composer-send"))
    expect(log.get_by_text(_TEXT, exact=True)).to_have_count(1)

    store.fail_uploads = True
    store.uploads_held = False
    expect(alerts(page)).to_have_text("berth.png didn't upload. The message is back in the box.")
    expect(page.get_by_test_id("composer-input")).to_have_value(_TEXT)
    expect(log.get_by_text(_TEXT, exact=True)).to_have_count(0)
    expect(_cards(journey, "error")).to_have_count(1)
    assert journey.state.inbox_requests == []

    store.fail_uploads = False
    journey.press(page.get_by_role("button", name="Retry berth.png"))
    expect(_cards(journey, "ready")).to_have_count(1)
    journey.send()
    expect(alerts(page)).to_have_count(0)
    _expect_strip_empty(journey)
    _expect_image(journey)
    assert len(_sent_ids(journey)) == 1


def test_files_stay_with_the_agent_they_were_chosen_for(journey: Journey) -> None:
    page, store = journey.page, journey.state.attachments
    _open_idle(journey)
    store.uploads_held = True
    _attach(journey, _IMAGE)
    page.get_by_test_id("composer-input").fill(_TEXT)
    journey.choose("#102 · Busy Worker")
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)
    _expect_strip_empty(journey)
    expect(page.get_by_test_id("composer-input")).to_have_value("")

    # The upload goes on while another conversation is on screen.
    with answered(page, "/parts"):
        store.uploads_held = False
    journey.choose("#101 · Idle Worker")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    expect(_cards(journey, "ready")).to_have_count(1)
    expect(page.get_by_test_id("composer-input")).to_have_value(_TEXT)
    journey.send()
    _expect_image(journey)
    assert len(_sent_ids(journey)) == 1
