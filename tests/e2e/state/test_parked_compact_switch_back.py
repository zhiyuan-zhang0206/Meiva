from __future__ import annotations

import contextlib
import re
import time
from typing import Any, cast

import httpx
import psycopg
import pytest
from playwright.sync_api import Page, Route, expect

from base.api_contracts.agent_contract import AgentStatus
from base.config import settings
from base.db import Database
from base.sessions.tests.poll_until import poll_until
from tests.e2e._credentials import gateway_get, gateway_post
from tests.e2e._db import enqueue_compact_history_fixture, wait_for_status
from tests.e2e._timeline import (
    fixture_timeline_page,
    observe_browser_timeline_reads,
    read_timeline,
)
from tests.e2e.fakes.scenarios.parked_compact import (
    POST_COMPACT_NARRATION,
    REPLY_1,
    REPLY_2,
    REPLY_3,
)
from tests.e2e.fixture_environment import E2EEnv
from tests.fixtures.gateway_config import post_spawn


def _timeline(gateway_url: str, agent_id: int) -> list[dict[str, Any]]:
    return read_timeline(gateway_url, agent_id, limit=1000, timeout=90.0)


def _wait_kind(gateway_url: str, agent_id: int, kind: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        items = _timeline(gateway_url, agent_id)
        if any(it["kind"] == kind for it in items):
            return
        time.sleep(0.5)
    items = _timeline(gateway_url, agent_id)
    raise RuntimeError(
        f"kind={kind!r} never appeared for agent {agent_id} within {timeout}s; "
        f"last items: {[it['kind'] for it in items][-8:]}"
    )


def _wait_idle_intent(agent_id: int) -> None:

    def idle() -> tuple[bool, object]:
        with psycopg.connect(settings.data_plane.db_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT status, runtime_owner, runtime_generation FROM agents_meta WHERE id = %s",
                (agent_id,),
            )
            row = cur.fetchone()
        if row is None:
            return False, row
        status, owner, generation = row
        unadmitted = owner is None and generation is None
        hosted = owner is not None and generation is not None
        return status == AgentStatus.IDLING.value and (unadmitted or hosted), row

    poll_until(
        idle,
        timeout=90.0,
        interval=0.3,
        what=f"agent {agent_id} has idle intent and a coherent hosted identity",
    )


def _sidebar_row(page: Page, agent_id: int):
    return page.locator("li.agent-row-item").get_by_role(
        "button", name=re.compile(rf"^#{agent_id}\b")
    )


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_switch_back_at_bottom_stays_there_after_unread_refresh(e2e_env: E2EEnv) -> None:
    page = e2e_env.page
    agent = e2e_env.agent_id
    gateway_url = e2e_env.gateway_url
    resp = post_spawn(gateway_url, {"spawner": "user"}, timeout=30.0)
    _ = resp.raise_for_status()
    other = cast(dict[str, int], resp.json())["id"]
    messages = [
        {
            "item_id": f"{index}.0",
            "kind": "agent_chat",
            "payload": f"Reply {index}",
            "created_at": "2026-11-10T00:00:00Z",
            "show_timestamp": False,
            "source": None,
            "inbound_id": None,
            "publication_key": f"harness:claude:reply-{index}",
        }
        for index in range(101, 133)
    ]
    tail = fixture_timeline_page(messages, agent_id=agent)
    delivery: dict[str, object] = {
        "id": 1,
        "agent_id": agent,
        "mode": "prefix",
        "source_key": "harness:claude:reply-101",
        "content": "Reply 101",
        "suggestions": [],
        "created_at": "2026-11-10T00:00:00Z",
        "seen": False,
    }
    feed: dict[str, object] = {"mode": "prefix", "seen_id": 0, "items": []}

    def timeline(route: Route) -> None:
        body: dict[str, object] = (
            {**tail, "items": []} if "after_seq=" in route.request.url else tail
        )
        route.fulfill(json=body)

    def mark_seen(route: Route) -> None:
        feed["seen_id"] = 1
        route.fulfill(json={"seen_id": 1, "advanced": True})

    seen_url = f"**/api/keyed/v1/agents/{agent}/user-messages/seen"
    _ = page.route(re.compile(rf"/api/agents/{agent}/timeline/v2(?:\?|$)"), timeline)
    _ = page.route(
        re.compile(rf"/api/agents/{agent}/user-messages\?"), lambda route: route.fulfill(json=feed)
    )
    _ = page.route(seen_url, mark_seen)

    try:
        _ = page.goto(e2e_env.agent_url)
        _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
        expect(page.get_by_text("Reply 132", exact=True)).to_be_visible(timeout=15_000)
        viewport = page.locator('[data-slot="scroll-area-viewport"]').filter(
            has=page.get_by_role("log")
        )
        viewport.hover()
        page.mouse.wheel(0, 10_000)
        at_bottom = "v => v.scrollHeight > v.clientHeight && Math.abs(v.scrollHeight - v.clientHeight - v.scrollTop) <= 1"
        expect(page.get_by_test_id("scroll-to-bottom")).to_have_count(0)
        assert viewport.evaluate(at_bottom)

        _sidebar_row(page, other).click()
        other_timeline = page.locator(f'[data-timeline-column][data-thread-key="{other}"]')
        expect(other_timeline).to_be_visible(timeout=15_000)
        feed["items"] = [delivery]
        with (
            page.expect_response(
                lambda response: (
                    f"/api/agents/{agent}/user-messages?" in response.url
                    and response.request.method == "GET"
                )
            ) as source_read,
            page.expect_response(
                lambda response: (
                    response.url == f"{gateway_url}/api/keyed/v1/agents/{agent}/user-messages/seen"
                    and response.request.method == "POST"
                )
            ) as seen_write,
        ):
            _sidebar_row(page, agent).click()
        assert source_read.value.ok, "the user message refresh failed"
        assert source_read.value.json()["items"] == [delivery]
        assert seen_write.value.ok, "the selected conversation seen update failed"
        assert seen_write.value.request.post_data_json == {"up_to_id": delivery["id"]}
        page.wait_for_url(re.compile(rf"[?&]agent_id={agent}\b"))
        expect(page.get_by_test_id("cold-load-ring")).to_have_count(0)
        _ = page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        assert viewport.evaluate(at_bottom), (
            "the unread refresh moved the timeline away from the bottom"
        )
        expect(page.get_by_test_id("scroll-to-bottom")).to_have_count(0)
    finally:
        with contextlib.suppress(httpx.HTTPError):
            _ = gateway_post(f"{gateway_url}/api/agents/{other}/release", timeout=5.0)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.parked_compact:build")
def test_switch_back_after_parked_compact_shows_post_compact_state(
    e2e_env: E2EEnv, database: Database
) -> None:
    page = e2e_env.page
    agent_a = e2e_env.agent_id
    gateway_url = e2e_env.gateway_url

    resp = post_spawn(gateway_url, {"spawner": "user"}, timeout=30.0)
    resp.raise_for_status()
    agent_b = int(resp.json()["id"])
    try:
        _wait_idle_intent(agent_b)

        observe_browser_timeline_reads(page)
        page.goto(e2e_env.agent_url)
        page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=10_000)

        for reply in (REPLY_1, REPLY_2, REPLY_3):
            page.fill('[data-testid="composer-input"]', "\u4f60\u597d")
            page.click('[data-testid="composer-send"]')
            page.wait_for_selector(f"text={reply}", timeout=30_000)
            wait_for_status(agent_a, AgentStatus.IDLING.value)

        page.wait_for_selector(f'button:has-text("#{agent_b}")', timeout=15_000)
        _sidebar_row(page, agent_b).click()
        page.wait_for_function(f"location.href.includes('agent_id={agent_b}')", timeout=15_000)

        _wait_for_parked_compact_sync(page, gateway_url, agent_a, database)

        switch_back_reads: list[str] = []
        page.on(
            "request",
            lambda req: (
                switch_back_reads.append(req.url)
                if (
                    f"/api/agents/{agent_a}/timeline/v2" in req.url
                    or f"/api/agents/{agent_a}/conversation-snapshot" in req.url
                )
                else None
            ),
        )
        page.evaluate(
            """(agentId) => {
                window.__refreshReads = [];
                const orig = window.fetch;
                window.fetch = (input, init) => {
                    const url = String(input);
                    if (
                        url.includes('/api/agents/' + agentId + '/conversation-snapshot') ||
                        url.includes('/api/agents/' + agentId + '/timeline/v2')
                    ) {
                        window.__refreshReads.push(url);
                    }
                    return orig(input, init);
                };
            }""",
            str(agent_a),
        )
        _sidebar_row(page, agent_a).click()
        page.wait_for_function(f"location.href.includes('agent_id={agent_a}')", timeout=15_000)

        page.wait_for_selector(f"text={POST_COMPACT_NARRATION}", timeout=15_000)
        page.evaluate(
            """() => {
              for (const btn of document.querySelectorAll('[data-testid="turn-toggle"][data-expanded="false"]')) {
                btn.click();
              }
            }"""
        )
        page.wait_for_selector("text=Compact request", timeout=15_000)
        assert (
            not page.evaluate("() => window.__refreshReads.length > 0") and not switch_back_reads
        ), (
            "V2 RuntimeTimelinePool should switch back after a parked compact with 0 HTTP reads, "
            f"got {switch_back_reads}"
        )
        expect(page.get_by_text(REPLY_2, exact=False)).to_be_visible(timeout=15_000)
        expect(page.get_by_text(REPLY_3, exact=False)).to_be_visible(timeout=15_000)
    finally:
        with contextlib.suppress(httpx.HTTPError):
            gateway_post(f"{gateway_url}/api/agents/{agent_b}/release", timeout=5.0)


def _wait_for_parked_compact_sync(
    page: Page, gateway_url: str, agent: int, database: Database
) -> None:
    path = f"/api/agents/{agent}/timeline/v2"
    enqueue_compact_history_fixture(agent, database=database)
    _wait_kind(gateway_url, agent, "inbound_compact_request")
    wait_for_status(agent, AgentStatus.IDLING.value)
    head = "0"

    def narration_published() -> tuple[bool, object]:
        nonlocal head
        response = gateway_get(f"{gateway_url}{path}", timeout=5)
        _ = response.raise_for_status()
        tail = cast(dict[str, object], response.json())
        head = str(tail["head_seq"])
        items = cast(list[dict[str, object]], tail["items"])
        has_narration = any(
            isinstance(body := item.get("body"), dict)
            and cast(dict[str, object], body).get("text") == POST_COMPACT_NARRATION
            for item in items
        )
        return has_narration, head

    poll_until(narration_published, timeout=45, interval=0.1, what="the post-compact narration")
    _ = page.wait_for_function(
        "([agent, head]) => {"
        "  const entry = window.__e2eTimelineReads[agent];"
        "  return entry?.pending === 0 && entry.scannedAfterCompact !== null"
        "    && BigInt(entry.scannedAfterCompact) >= BigInt(head);"
        "}",
        arg=[agent, head],
        timeout=45_000,
    )
