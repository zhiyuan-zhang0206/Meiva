# meiva:link services/desktop/browser/docs/tab-groups.md
from __future__ import annotations

from typing import Any

from services.desktop.browser import page_lifecycle
from services.desktop.browser.tests.browser_mcp_daemon.test_page_ledger_across_restarts import (
    Rig,
    open_page,
)


def _warnings(records: list[dict[str, Any]]) -> list[str]:
    return [r["message"] for r in records if r["level"].name == "WARNING"]


async def test_close_page_after_a_daemon_restart_ungroups_the_last_tab_first() -> None:
    rig = Rig()
    d1, _ = rig.start()
    await open_page(d1, 7, "https://a.example/")
    (target,) = rig.store.records
    await open_page(d1, 7, "https://b.example/")
    await d1.call_tool_for_agent(
        "close_page", {"pageId": rig.browser.page_id_of("https://b.example/")}, 7
    )
    assert rig.selection.selected == {}
    rig.browser.released.clear()

    d2, up2 = rig.start()
    page_id = rig.browser.page_id_of("https://a.example/")
    result = await d2.call_tool_for_agent("close_page", {"pageId": page_id}, 7)

    assert not result.is_error
    assert rig.browser.released == [target]
    assert rig.browser.saved_groups == []
    assert target not in rig.browser.targets and page_id not in up2.pages
    assert rig.store.records == {}


async def test_close_page_of_a_tab_that_cannot_be_told_apart_still_closes_and_says_so(
    loguru_records: list[dict[str, Any]],
) -> None:
    rig = Rig()
    d1, _ = rig.start()
    await open_page(d1, 7, "https://same.example/")
    await open_page(d1, 7, "https://same.example/")

    d2, up2 = rig.start()
    page_id = max(up2.pages)
    result = await d2.call_tool_for_agent("close_page", {"pageId": page_id}, 7)

    assert not result.is_error and page_id not in up2.pages
    assert rig.browser.released == []
    assert any(f"which Chrome tab page {page_id} is" in m for m in _warnings(loguru_records))


async def test_a_ledger_close_ungroups_a_page_whose_grouping_landed_after_the_last_read() -> None:
    rig = Rig()
    rig.browser.grouping_fails = True
    d, _ = rig.start()
    await open_page(d, 7, "https://a.example/")
    (target,) = rig.store.records
    assert rig.store.records[target].grouped is False

    def grouping_lands(read: int) -> None:
        if read == 2:
            rig.browser.titles[target] = "Meiva #7"

    rig.browser.on_state_read = grouping_lands
    await page_lifecycle.release_agent_page(d, 7)

    assert rig.browser.closed == [target]
    assert rig.browser.saved_groups == []


async def test_close_page_ungroups_the_last_tab_of_a_group_still_titled_short() -> None:
    rig = Rig()
    target = rig.browser.add_tab("https://a.example/", title="M #7")
    d, up = rig.start()
    page_id = rig.browser.page_id_of("https://a.example/")
    result = await d.call_tool_for_agent("close_page", {"pageId": page_id}, 7)

    assert not result.is_error and page_id not in up.pages
    assert rig.browser.released == [target]
    assert rig.browser.saved_groups == []
