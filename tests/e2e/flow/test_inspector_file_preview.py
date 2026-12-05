from __future__ import annotations

import pytest
from playwright.sync_api import Locator, expect

from base.paths import resolve_meiva_home, workspace_dir
from tests.e2e.fixture_environment import E2EEnv


def _icon_button_size(button: Locator) -> tuple[float, float, float, float]:
    expect(button).to_be_visible()
    bounds = button.bounding_box()
    icon = button.locator("svg").first.bounding_box()
    assert bounds is not None and icon is not None
    return bounds["width"], bounds["height"], icon["width"], icon["height"]


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_closing_timeline_file_keeps_inspector_closed(e2e_env: E2EEnv) -> None:
    file_path = workspace_dir(e2e_env.agent_id, home=resolve_meiva_home()) / "notes.md"
    _ = file_path.write_text("# Preview fixture\n", encoding="utf-8")

    page = e2e_env.page
    _ = page.goto(e2e_env.agent_url)
    expect(page.get_by_test_id("sse-ready")).to_be_attached(timeout=10_000)
    page.get_by_test_id("open-inspector").click()
    inspector = page.get_by_test_id("shared-inspector")
    expect(inspector).to_be_visible()

    page.get_by_test_id("composer-input").fill(f"[Read the fixture]({file_path})")
    page.get_by_test_id("composer-send").click()
    page.get_by_role("link", name="Read the fixture").click()

    expect(inspector).to_have_count(0)
    preview = page.get_by_test_id("workspace-file-view")
    expect(preview.get_by_role("heading", name="Preview fixture")).to_be_visible()
    close_file = page.get_by_role("button", name="Close notes.md")
    collapse = page.get_by_test_id("context-panel-collapse")
    reopen = page.get_by_test_id("context-panel-toggle")
    left_size = _icon_button_size(page.get_by_test_id("sidebar-collapse"))
    assert _icon_button_size(close_file) == left_size
    assert _icon_button_size(collapse) == left_size
    assert _icon_button_size(page.get_by_test_id("open-inspector")) == left_size

    collapse.click()
    expect(preview).to_have_count(0)
    expect(inspector).to_have_count(0)
    expect(reopen).to_be_visible()
    reopen.click()
    page.get_by_test_id("open-inspector").click()
    expect(inspector).to_be_visible()
    page.get_by_role("link", name="Read the fixture").click()
    expect(preview).to_be_visible()
    close_file.click()
    expect(preview).to_have_count(0)
    expect(inspector).to_have_count(0)
    assert _icon_button_size(reopen) == left_size
    reopen.click()
    expect(collapse).to_be_visible()
    expect(inspector).to_have_count(0)
