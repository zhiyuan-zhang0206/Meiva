"""The dock above the composer: what an Agent has going, and the way from there to the others."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from playwright.sync_api import Locator, expect

from base.api_contracts.conversation.chat.live_chat import (
    ActiveSchedule,
    LiveDescendant,
    LiveShell,
    SetChatVisibility,
)
from base.api_contracts.runtime.agent.agent_contract import Harness

from .mock_state import BUSY_AGENT_ID, BUSY_TEXT, IDLE_AGENT_ID, IDLE_TEXT, NODE_ID
from .pages import Journey, expect_on_top

_GOAL = "Load the ship"


def _shell(number: int, label: str) -> dict[str, object]:
    return LiveShell(
        task_id=f"shell:{number}",
        shell_session_id=number,
        label=label,
        started_at=datetime.now(UTC),
        inspectable=True,
    ).model_dump(mode="json")


def _give_work(journey: Journey) -> None:
    """Give 101 a shell, a schedule, a sub-agent of its harness, and 102 as a child."""
    schedule = ActiveSchedule(
        id=3,
        external_id=None,
        source="platform",
        name="Check the tide",
        status="scheduled",
        trigger_kind="every",
        cron_expr=None,
        interval_seconds=3600,
        run_at=None,
        timezone="UTC",
        next_launch_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    reader = LiveDescendant(
        source="harness",
        external_id="reader-1",
        label="Log reader",
        status="running",
        harness=Harness.CODEX,
        node=NODE_ID,
        working=True,
        active=True,
        liveness="working",
    )
    journey.state.change_row(BUSY_AGENT_ID, parent={"agent": IDLE_AGENT_ID, "alias": "101"})
    journey.state.change_row(
        IDLE_AGENT_ID,
        active=True,
        liveness="active",
        shells=[_shell(7, "npm run dev")],
        active_shells_count=1,
        active_schedules=[schedule.model_dump(mode="json")],
        active_schedules_count=1,
        descendants=[reader.model_dump(mode="json")],
        active_descendants_count=2,
    )


def _open_idle(journey: Journey) -> None:
    journey.open("?agent_id=101")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)


def _tab(journey: Journey, name: str) -> Locator:
    return journey.page.get_by_role("tablist", name="Agent dock tabs").get_by_role("tab", name=name)


def _panel(journey: Journey, section: str) -> Locator:
    return journey.page.get_by_test_id(f"dock-panel-{section}")


def _show(journey: Journey, tab: str, section: str) -> Locator:
    """Open one tab; no other panel stays open beside it."""
    journey.press(_tab(journey, tab))
    panel = _panel(journey, section)
    expect_on_top(panel)
    expect(_tab(journey, tab)).to_have_attribute("aria-selected", "true")
    expect(journey.page.locator('[data-testid^="dock-panel-"]')).to_have_count(1)
    return panel


def test_the_dock_follows_the_agents_work_as_it_changes(journey: Journey) -> None:
    page, state = journey.page, journey.state
    dock = page.get_by_test_id("composer-dock")
    _open_idle(journey)
    expect(dock).to_have_count(0)

    state.set_steps(IDLE_AGENT_ID, _GOAL, {"Weigh the crates": "in_progress", "Sail": "pending"})
    expect(_tab(journey, "Steps")).to_contain_text("0/2")
    steps = _show(journey, "Steps", "steps")
    expect(steps.get_by_test_id("agent-steps-goal")).to_have_text(_GOAL)
    state.set_steps(IDLE_AGENT_ID, _GOAL, {"Weigh the crates": "done", "Sail": "in_progress"})
    expect(_tab(journey, "Steps")).to_contain_text("1/2")
    expect(steps.locator('[data-step-status="in_progress"]')).to_have_text("Sail")

    _give_work(journey)
    expect(_show(journey, "1 running shell", "shells")).to_contain_text("npm run dev")
    tree = _show(journey, "1 active descendant", "descendants")
    expect(tree).to_contain_text("Log reader")
    expect(tree.get_by_text("#102 · Busy Worker", exact=True)).to_have_count(0)
    expect(_show(journey, "1 active schedule", "schedules")).to_contain_text("Check the tide")
    expect_on_top(page.get_by_test_id("composer-input"))

    # Domain liveness can change independently of the rows in the dock.
    state.change_row(IDLE_AGENT_ID, active_descendants_count=3)
    expect(_tab(journey, "1 active descendant")).to_be_visible()
    journey.open_drawer()
    expect(page.get_by_role("button", name="1 active descendant")).to_be_visible()
    if journey.phone:
        journey.press(page.get_by_role("button", name="Close sidebar"))

    state.change_row(IDLE_AGENT_ID, active_schedules=[], active_schedules_count=0)
    expect(_tab(journey, "1 active schedule")).to_have_count(0)
    expect(_panel(journey, "schedules")).to_have_count(0)


def test_a_descendant_opens_from_the_dock_and_each_agent_keeps_its_own(journey: Journey) -> None:
    page, state = journey.page, journey.state
    state.set_steps(BUSY_AGENT_ID, "Haul the anchor", {"Heave": "in_progress"})
    _open_idle(journey)
    _give_work(journey)
    _ = state.write_chat_view(
        BUSY_AGENT_ID, SetChatVisibility(action="set_chat_visibility", hidden=True)
    )
    worker = LiveDescendant(
        agent=UUID(BUSY_AGENT_ID),
        alias="102",
        label="Busy Worker",
        status="running",
        harness=Harness.CODEX,
        node=NODE_ID,
    ).model_dump(mode="json")
    helper = LiveDescendant(
        source="harness",
        external_id="helper-102",
        label="Worker helper",
        status="running",
        harness=Harness.CODEX,
        node=NODE_ID,
    )
    state.change_row(
        BUSY_AGENT_ID, descendants=[helper.model_dump(mode="json")], active_descendants_count=1
    )
    state.change_row(
        IDLE_AGENT_ID,
        active_descendants_count=3,
        descendants=[
            worker,
            helper.model_copy(update={"parent_id": BUSY_AGENT_ID}).model_dump(mode="json"),
            LiveDescendant(
                source="harness",
                external_id="reader-1",
                label="Log reader",
                status="running",
                harness=Harness.CODEX,
                node=NODE_ID,
            ).model_dump(mode="json"),
        ],
    )
    tree = _show(journey, "3 active descendants", "descendants")
    journey.press(tree.get_by_text("#102 · Busy Worker", exact=True))

    # The other Agent's dock has its own tabs, and is closed until the user opens it.
    journey.expect_agent(BUSY_AGENT_ID, "Busy Worker", BUSY_TEXT)
    expect(page.get_by_test_id("composer-dock")).to_have_attribute("data-composer-dock", "closed")
    expect(page.get_by_role("tablist", name="Agent dock tabs").get_by_role("tab")).to_have_count(2)
    expect(_show(journey, "1 active descendant", "descendants")).to_contain_text("Worker helper")
    expect(_show(journey, "Steps", "steps")).to_contain_text("Heave")

    _ = page.go_back()
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    expect_on_top(_panel(journey, "descendants"))
    expect(_tab(journey, "Steps")).to_have_count(0)
    # The dock waits for the list, which a fresh page does not have yet.
    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    expect_on_top(_panel(journey, "descendants"))
    _ = page.go_forward()
    journey.expect_agent(BUSY_AGENT_ID, "Busy Worker", BUSY_TEXT)
    expect_on_top(_panel(journey, "steps"))
    _ = page.reload(wait_until="domcontentloaded")
    journey.expect_agent(BUSY_AGENT_ID, "Busy Worker", BUSY_TEXT)
    expect_on_top(_panel(journey, "steps"))


def test_an_icon_in_the_list_opens_that_agents_dock(journey: Journey) -> None:
    page = journey.page
    _open_idle(journey)
    journey.state.change_row(
        BUSY_AGENT_ID, shells=[_shell(8, "make harbor")], active_shells_count=1
    )
    journey.open_drawer()
    icon = page.get_by_role("button", name="1 running shell")
    for _ in range(2):
        expect_on_top(icon)
        journey.press(icon)
        journey.expect_drawer_closed()
        journey.expect_agent("102", "Busy Worker", BUSY_TEXT)
        expect_on_top(_panel(journey, "shells").get_by_text("make harbor"))
        # Asking again for the same Agent opens it again, also after the user closed it.
        journey.press(page.get_by_role("button", name="Collapse dock"))
        expect(_panel(journey, "shells")).to_have_count(0)
        journey.open_drawer()


def test_messages_wait_in_the_dock_until_the_turn_reads_them(journey: Journey) -> None:
    page, state = journey.page, journey.state
    journey.open("?agent_id=102")
    journey.expect_agent("102", "Busy Worker", BUSY_TEXT)
    log = page.get_by_role("log")
    texts = ["Check berth four.", "And berth five."]
    for count, text in enumerate(texts, start=1):
        journey.send(text)
        expect(_tab(journey, "Pending")).to_contain_text(str(count))
        expect_on_top(_panel(journey, "pending").get_by_text(text, exact=True))
        expect(log.get_by_text(text, exact=True)).to_have_count(0)
    # Another conversation has none of them.
    journey.choose("#101 · Idle Worker")
    journey.expect_agent("101", "Idle Worker", IDLE_TEXT)
    expect(page.get_by_test_id("composer-dock")).to_have_count(0)
    journey.choose("#102 · Busy Worker")
    expect(_panel(journey, "pending").get_by_role("listitem")).to_have_text(texts)

    state.read_inbox(BUSY_AGENT_ID)
    expect(page.get_by_test_id("composer-dock")).to_have_count(0)
    for text in texts:
        expect(log.get_by_text(text, exact=True)).to_have_count(1)
    expect_on_top(log.get_by_text(texts[-1], exact=True))
    expect_on_top(page.get_by_role("button", name="Stop current turn"))
    _ = page.reload(wait_until="domcontentloaded")
    for text in texts:
        expect(log.get_by_text(text, exact=True)).to_have_count(1)
    expect(page.get_by_test_id("composer-dock")).to_have_count(0)
