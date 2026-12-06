from __future__ import annotations

import re
from typing import cast
from urllib.parse import urlencode

import psycopg
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from base.config import settings
from base.db.tests.identity_rows import create_agent
from base.paths import resolve_meiva_home, workspace_dir
from tests.e2e.fixture_environment import E2EEnv


def _file_link(e2e_env: E2EEnv) -> str:
    file_path = workspace_dir(e2e_env.agent_id, home=resolve_meiva_home()) / "notes.md"
    _ = file_path.write_text("# Preview fixture\n", encoding="utf-8")
    page = e2e_env.page
    _ = page.goto(e2e_env.agent_url)
    expect(page.get_by_test_id("sse-ready")).to_be_attached(timeout=10_000)
    page.get_by_test_id("composer-input").fill(f"[Read the fixture]({file_path})")
    page.get_by_test_id("composer-send").click()
    expect(page.get_by_role("link", name="Read the fixture")).to_be_visible()
    return str(file_path)


def _settings_with_open_inspector(route: Route) -> None:
    if route.request.method != "GET":
        route.fallback()
        return
    response = route.fetch()
    body = cast(dict[str, list[dict[str, object]]], response.json())
    body["settings"] = [
        row for row in body["settings"] if row["key"] != "display.inspector_open"
    ] + [{"key": "display.inspector_open", "value": True}]
    route.fulfill(response=response, json=body)


def _icon_button_size(button: Locator) -> tuple[float, float, float, float]:
    expect(button).to_be_visible()
    bounds = button.bounding_box()
    icon = button.locator("svg").first.bounding_box()
    assert bounds is not None and icon is not None
    return bounds["width"], bounds["height"], icon["width"], icon["height"]


def _verify_collapsed_reload_and_file_deep_link(e2e_env: E2EEnv, path: str) -> None:
    page = e2e_env.page
    collapse = page.get_by_test_id("context-panel-collapse")
    reveal = page.get_by_test_id("context-panel-toggle")
    inspector = page.get_by_test_id("shared-inspector")
    collapse.click()
    _ = page.route("**/api/settings", _settings_with_open_inspector)
    with page.expect_response(lambda response: response.url.endswith("/api/settings")) as settings:
        _ = page.reload()
    assert settings.value.ok
    assert _icon_button_size(reveal) == _icon_button_size(page.get_by_test_id("sidebar-collapse"))
    expect(inspector).to_have_count(0)
    expect(collapse).to_have_count(0)

    page.unroute("**/api/settings", _settings_with_open_inspector)
    _ = page.goto(f"{e2e_env.agent_url}&{urlencode({'view': path})}")
    expect(page.get_by_test_id("workspace-file-view")).to_be_visible()
    expect(collapse).to_be_visible()
    expect(inspector).to_have_count(0)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_inspector_and_file_navigation_keep_the_desktop_panel_open(e2e_env: E2EEnv) -> None:
    path = _file_link(e2e_env)
    page = e2e_env.page
    collapse = page.get_by_test_id("context-panel-collapse")
    reveal = page.get_by_test_id("context-panel-toggle")
    inspector = page.get_by_test_id("shared-inspector")
    toggle = page.get_by_test_id("open-inspector")
    preview = page.get_by_test_id("workspace-file-view")
    link = page.get_by_role("link", name="Read the fixture")

    collapse.click()
    expect(reveal).to_be_visible()
    link.click()
    expect(preview.get_by_role("heading", name="Preview fixture")).to_be_visible()

    file_url = page.url
    toggle.click()
    expect(inspector).to_be_visible()
    expect(page).to_have_url(file_url)
    toggle.click()
    expect(preview).to_be_visible()
    expect(collapse).to_be_visible()

    toggle.click()
    expect(inspector).to_be_visible()
    link.click()
    expect(inspector).to_have_count(0)
    expect(preview).to_be_visible()
    expect(page).to_have_url(file_url)

    page.get_by_role("button", name="Close notes.md").click()
    expect(page.get_by_role("tab", name="Shared context", selected=True)).to_be_visible()
    expect(collapse).to_be_visible()
    expect(inspector).to_have_count(0)

    link.click()
    expect(preview).to_be_visible()
    _ = page.go_back()
    expect(page.get_by_role("tab", name="Shared context", selected=True)).to_be_visible()
    toggle.click()
    expect(inspector).to_be_visible()
    _ = page.go_forward()
    expect(preview).to_be_visible()
    expect(inspector).to_have_count(0)

    assert _icon_button_size(collapse) == _icon_button_size(page.get_by_test_id("sidebar-collapse"))
    _verify_collapsed_reload_and_file_deep_link(e2e_env, path)


def _roster_with_shell(route: Route, agent_id: int) -> None:
    response = route.fetch()
    body = cast(dict[str, list[dict[str, object]]], response.json())
    for agent in body["agents"]:
        if agent["agent_id"] == agent_id:
            agent["active_shells_count"] = 1
    route.fulfill(response=response, json=body)


def _mobile_file_and_inspector(page: Page) -> None:
    back = page.get_by_role("button", name="Back to messages")
    inspector = page.get_by_test_id("shared-inspector")
    preview = page.get_by_test_id("workspace-file-view")
    page.get_by_role("link", name="Read the fixture").click()
    expect(preview).to_be_visible()
    page.get_by_role("button", name="Open inspector").click()
    expect(inspector).to_be_visible()
    page.get_by_role("button", name="Close inspector").click()
    expect(preview).to_be_visible()
    expect(back).to_be_visible()
    page.get_by_role("button", name="Close notes.md").click()
    expect(page.get_by_role("tab", name="Shared context", selected=True)).to_be_visible()
    expect(back).to_be_visible()
    back.click()
    expect(back).to_have_count(0)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_sidebar_activity_opens_the_panel_on_desktop_and_mobile(e2e_env: E2EEnv) -> None:
    page = e2e_env.page
    _ = page.route(
        "**/api/agents/roster", lambda route: _roster_with_shell(route, e2e_env.agent_id)
    )
    _ = _file_link(e2e_env)
    collapse = page.get_by_test_id("context-panel-collapse")
    inspector = page.get_by_test_id("shared-inspector")
    capsule = page.get_by_role("button", name="1 running shell", exact=True)

    collapse.click()
    capsule.click()
    expect(inspector).to_be_visible()
    page.get_by_test_id("open-inspector").click()
    expect(page.get_by_role("tab", name="Shared context", selected=True)).to_be_visible()
    expect(collapse).to_be_visible()

    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.get_by_role("button", name="Back to messages")).to_have_count(0)
    page.get_by_role("button", name=re.compile(r"^Open sidebar\b")).click()
    capsule.click()
    expect(inspector).to_be_visible()
    page.get_by_role("button", name="Close inspector").click()
    expect(page.get_by_role("tab", name="Shared context", selected=True)).to_be_visible()
    page.get_by_role("button", name="Back to messages").click()
    _mobile_file_and_inspector(page)


def _inspect_with_worker(route: Route, worker_id: int) -> None:
    response = route.fetch()
    body = cast(dict[str, object], response.json())
    background = cast(dict[str, object], body["background_work"])
    background["meiva_workers"] = [
        {
            "id": worker_id,
            "source": "platform",
            "label": "Preview worker",
            "harness": "meiva",
            "status": "idling",
            "last_active_at": "2026-11-30T08:58:00Z",
            "active_workers_count": 0,
            "active_shells_count": 0,
            "active_schedules_count": 0,
        }
    ]
    route.fulfill(response=response, json=body)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_mobile_inspector_worker_link_reveals_the_worker_conversation(e2e_env: E2EEnv) -> None:
    with psycopg.connect(settings.data_plane.db_url) as conn:
        worker = create_agent(conn)
        _ = conn.execute(
            "INSERT INTO agents_meta (id, status, spawner, display_to_user) "
            "VALUES (%s, 'idling', 'user', TRUE)",
            (worker,),
        )
    page = e2e_env.page
    page.set_viewport_size({"width": 390, "height": 844})
    _ = page.route(
        f"**/api/agents/{e2e_env.agent_id}/inspect/live",
        lambda route: _inspect_with_worker(route, worker),
    )
    _ = _file_link(e2e_env)
    preview = page.get_by_test_id("workspace-file-view")
    page.get_by_role("link", name="Read the fixture").click()
    expect(preview).to_be_visible()
    file_url = page.url
    page.get_by_role("button", name="Open inspector").click()
    page.get_by_test_id("shared-inspector").get_by_role(
        "link", name=re.compile("Preview worker")
    ).click()
    expect(page).to_have_url(re.compile(rf"[?&]agent_id={worker}$"))
    expect(page.get_by_role("button", name="Back to messages")).to_have_count(0)
    _ = page.go_back()
    expect(page).to_have_url(file_url)
    expect(preview).to_be_visible()
