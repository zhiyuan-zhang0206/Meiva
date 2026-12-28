"""The Workbench beside the conversation, or over it on a phone, while the user moves around."""

from __future__ import annotations

from playwright.sync_api import Locator, expect

from .mock_state import BUSY_AGENT_ID, BUSY_TEXT, CREATED_AGENT_ID, IDLE_TEXT
from .pages import Journey, expect_on_top

_IDLE_DOCUMENT = "Release Summary"
_BUSY_DOCUMENT = "Loading plan"


def _begin(journey: Journey) -> None:
    journey.state.give_workspace(
        BUSY_AGENT_ID,
        {"to_user.md": f"# {_BUSY_DOCUMENT}\n", "cargo/manifest.md": "# Forty crates\n"},
    )
    journey.open("?agent_id=101")
    if journey.phone:
        journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
        expect(_workbench(journey)).to_have_count(0)


def _workbench(journey: Journey) -> Locator:
    return journey.page.get_by_role("complementary", name="Workbench")


def _show(journey: Journey) -> None:
    """Bring the Workbench on screen; a desktop has it there from the start."""
    if journey.phone:
        journey.press(journey.page.get_by_role("button", name="Show workbench"))


def _close(journey: Journey) -> None:
    name = "Back to conversation" if journey.phone else "Hide workbench"
    journey.press(journey.page.get_by_role("button", name=name))
    expect(_workbench(journey)).to_have_count(0)


def _expect_document(journey: Journey, title: str) -> None:
    selected = _workbench(journey).get_by_role("tab", selected=True)
    expect(selected).to_have_text("Shared context")
    expect(journey.page.get_by_test_id("document-content").get_by_role("heading")).to_have_text(
        title
    )
    expect_on_top(journey.page.get_by_test_id("document-content").get_by_text(title))


def _open_file(journey: Journey, folder: str, name: str) -> None:
    workbench = _workbench(journey)
    journey.press(workbench.get_by_role("tab", name="Files"))
    tree = workbench.get_by_role("tree", name="Path")
    journey.press(tree.get_by_role("button", name=folder, exact=True))
    journey.press(tree.get_by_role("button", name=name, exact=True))
    _expect_file(journey, name)


def _expect_file(journey: Journey, name: str) -> None:
    selected = _workbench(journey).get_by_role("tab", selected=True)
    expect(selected).to_have_text(name)
    expect_on_top(selected)
    expect(journey.page.get_by_test_id("path-leaf")).to_have_text(name)


def _expect_conversation(journey: Journey, alias: str, label: str, message: str) -> None:
    """The conversation is there to read and answer, whatever was open before."""
    if journey.phone:
        expect(_workbench(journey)).to_have_count(0)
    journey.expect_agent(alias, label, message)


def test_the_workbench_opens_and_closes_without_taking_the_conversation(journey: Journey) -> None:
    page = journey.page
    _begin(journey)
    page.get_by_test_id("composer-input").fill("Half a thought")
    for _ in range(2):
        _show(journey)
        _expect_document(journey, _IDLE_DOCUMENT)
        _open_file(journey, "src", "app.py")
        expect_on_top(page.get_by_text("def compute_score"))
        journey.press(_workbench(journey).get_by_role("button", name="Close app.py"))
        expect(_workbench(journey).get_by_role("tab", name="app.py")).to_have_count(0)
        journey.press(_workbench(journey).get_by_role("tab", name="Shared context"))
        _close(journey)
        _expect_conversation(journey, "101", "Idle Worker", IDLE_TEXT)
        expect(page.get_by_test_id("composer-input")).to_have_value("Half a thought")
        if not journey.phone:
            journey.press(page.get_by_role("button", name="Show workbench"))


def test_each_agent_has_its_own_documents_files_and_tabs(journey: Journey) -> None:
    workbench = _workbench(journey)
    _begin(journey)
    _show(journey)
    _expect_document(journey, _IDLE_DOCUMENT)
    _open_file(journey, "src", "app.py")
    if journey.phone:
        _close(journey)

    journey.choose("#102 · Busy Worker")
    _expect_conversation(journey, "102", "Busy Worker", BUSY_TEXT)
    _show(journey)
    _expect_document(journey, _BUSY_DOCUMENT)
    expect(workbench.get_by_role("tab")).to_have_text(["Shared context", "Files"])
    _open_file(journey, "cargo", "manifest.md")
    expect_on_top(workbench.get_by_text("Forty crates"))
    journey.press(workbench.get_by_role("tab", name="Files"))
    tree = workbench.get_by_role("tree", name="Path")
    expect(tree.get_by_role("button", name="cargo", exact=True)).to_be_visible()
    expect(tree.get_by_role("button", name="src", exact=True)).to_have_count(0)
    if journey.phone:
        _close(journey)

    journey.choose("#101 · Idle Worker")
    _expect_conversation(journey, "101", "Idle Worker", IDLE_TEXT)
    _show(journey)
    tabs = workbench.get_by_role("tab")
    expect(tabs).to_have_text(["Shared context", "Files", "app.py"])
    journey.press(workbench.get_by_role("tab", name="app.py"))
    expect_on_top(journey.page.get_by_text("def compute_score"))


def test_back_opens_the_conversation_and_its_file_not_the_last_workbench(journey: Journey) -> None:
    page = journey.page
    _begin(journey)
    if journey.phone:
        journey.choose("#102 · Busy Worker")
        _show(journey)
    else:
        expect(_workbench(journey)).to_be_visible()
        journey.choose("#102 · Busy Worker")
    _expect_document(journey, _BUSY_DOCUMENT)

    _ = page.go_back()
    _expect_conversation(journey, "101", "Idle Worker", IDLE_TEXT)
    _ = page.go_forward()
    _expect_conversation(journey, "102", "Busy Worker", BUSY_TEXT)

    # A file is a step of its own, so returning to that step shows the file again.
    _show(journey)
    _open_file(journey, "cargo", "manifest.md")
    _ = page.go_back()
    expect(_workbench(journey).get_by_role("tab", selected=True)).to_have_text("Files")
    _ = page.go_back()
    _expect_conversation(journey, "101", "Idle Worker", IDLE_TEXT)
    _ = page.go_forward()
    _expect_conversation(journey, "102", "Busy Worker", BUSY_TEXT)
    _ = page.go_forward()
    _expect_file(journey, "manifest.md")


def test_a_new_agent_is_not_covered_by_the_workbench_left_open_before(journey: Journey) -> None:
    page = journey.page
    _begin(journey)
    journey.open_drawer()
    journey.press(page.get_by_role("button", name="New agent"))
    expect(page).to_have_url(f"{journey.origin}/?new=1")
    expect(_workbench(journey)).to_have_count(0)
    _ = page.go_back()
    _expect_conversation(journey, "101", "Idle Worker", IDLE_TEXT)
    _show(journey)
    _expect_document(journey, _IDLE_DOCUMENT)

    _ = page.go_forward()
    expect(_workbench(journey)).to_have_count(0)
    journey.press(page.get_by_role("button", name="Create"))
    expect(page).to_have_url(f"{journey.origin}/?agent_id={CREATED_AGENT_ID}")
    expect_on_top(page.get_by_test_id("composer-input"))
    expect(_workbench(journey)).to_have_count(0 if journey.phone else 1)
