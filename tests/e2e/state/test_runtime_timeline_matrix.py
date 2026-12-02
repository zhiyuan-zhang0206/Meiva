from collections.abc import Generator
from contextlib import contextmanager

import psycopg
import pytest
from playwright.sync_api import Page, expect
from pydantic import BaseModel

from base.api_contracts.runtime_event import RuntimeEventV2, RuntimeReplyBody
from base.config import settings
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.projection import AgentUpdated
from base.paths import meiva_home
from services.agent_runner.agent_host.tests.runtime_timeline_fixture import (
    MatrixTurn,
    Runtime,
    in_runtime_loop,
)
from tests.e2e._credentials import gateway_get, gateway_put
from tests.e2e.fixture_environment import E2EEnv

_DRAFT_MONITOR = """
    const BrowserEventSource = window.EventSource;
    window.EventSource = class extends BrowserEventSource {
      constructor(url, options) {
        super(url, options);
        if (!String(url).includes('timeline=2')) return;
        this.addEventListener('message', event => {
          const parsed = JSON.parse(event.data);
          for (const item of parsed.events ?? (Array.isArray(parsed) ? parsed : [parsed])) {
            if (item.role === 'timeline_head' && item.freshness === 'fresh') {
              document.documentElement.dataset.matrixHeadAgent = item.agent_id;
            }
            if (item.role === 'timeline_draft') {
              document.documentElement.dataset.matrixDraft = item.delta_seq;
            }
          }
        });
      }
    };
"""


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
@pytest.mark.parametrize("ops_proc", ["isolated-provider-home"], indirect=True, ids=["isolated"])
@pytest.mark.parametrize("harness", ["meiva", "codex", "claude_code", "antigravity"])
def test_timeline_draft_lost_hint_and_source_rehydration(
    e2e_env: E2EEnv, database_gate: ProcessDbGate, harness: Runtime, event_bus: EventBus
) -> None:
    page = e2e_env.page
    source = MatrixTurn.prepare(
        Database.from_settings(gate=database_gate),
        settings.data_plane.db_url,
        e2e_env.agent_id,
        harness,
        meiva_home(),
    )
    turn = in_runtime_loop(source.start())
    history = f"{e2e_env.gateway_url}/api/agents/{source.agent}/timeline/v2"
    preferences = gateway_put(
        f"{e2e_env.gateway_url}/api/settings/display.expand_working_block", json={"value": True}
    )
    assert preferences.status_code == 200
    _ = page.add_init_script(_DRAFT_MONITOR)
    with page.expect_response(
        lambda response: response.url.startswith(history + "?after_seq="), timeout=15_000
    ) as baseline:
        _ = page.goto(e2e_env.agent_url)
    assert baseline.value.ok
    _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    expect(page.locator("html")).to_have_attribute("data-matrix-head-agent", str(source.agent))
    assert _read_page(history).active_turn_id == turn.first.turn_id
    first = turn.first
    _publish(event_bus, first.model_dump_json())
    expect(page.locator("html")).to_have_attribute("data-matrix-draft", first.delta_seq)
    expect(page.get_by_text(first.text, exact=True)).to_be_visible(timeout=10_000)
    with page.expect_request(
        lambda request: request.url.startswith(history + "?after_seq="), timeout=10_000
    ):
        in_runtime_loop(turn.confirm())
    reply = _reply(e2e_env.page, history, source.reply)
    expect(page.get_by_text(first.text, exact=True)).to_have_count(0)
    _publish(event_bus, first.model_dump_json())
    _publish(event_bus, turn.delayed.model_dump_json())
    expect(page.locator("html")).to_have_attribute("data-matrix-draft", turn.delayed.delta_seq)
    expect(page.get_by_text(first.text, exact=False)).to_have_count(0)
    _assert_source_rehydrates(source, e2e_env, history, reply, event_bus)
    assert _read_page(history).active_turn_id == first.turn_id
    assert reply.turn_id == first.turn_id
    if first.block_id is not None:
        assert reply.block_id == first.block_id


class _ReadPage(BaseModel):
    route: str
    active_turn_id: str | None
    items: list[RuntimeEventV2]


def _read_page(history: str) -> _ReadPage:
    response = gateway_get(history)
    _ = response.raise_for_status()
    payload = _ReadPage.model_validate_json(response.content)
    assert payload.route == "v2"
    return payload


def _reply(page: Page, history: str, text: str) -> RuntimeEventV2:
    expect(page.get_by_text(text, exact=True)).to_be_visible(timeout=10_000)
    (reply,) = [
        item
        for item in _read_page(history).items
        if item.kind == "reply"
        and isinstance(item.body, RuntimeReplyBody)
        and item.body.text == text
    ]
    return reply


def _assert_source_rehydrates(
    source: MatrixTurn,
    e2e_env: E2EEnv,
    history: str,
    reply: RuntimeEventV2,
    event_bus: EventBus,
) -> None:
    page = e2e_env.page
    locator = page.locator(f'.timeline-item[data-item-id="{reply.source_key}"]')
    with _withheld_source(source, reply):
        with page.expect_response(
            lambda response: response.url.startswith(history) and "through_seq=" in response.url,
            timeout=15_000,
        ) as pending:
            _ = page.reload()
        assert pending.value.ok
        expect(page.locator("html")).to_have_attribute("data-matrix-head-agent", str(source.agent))
        locator.get_by_test_id("card-toggle").click(timeout=10_000)
        expect(locator).to_contain_text("Content is temporarily unavailable.", timeout=10_000)
        (placeholder,) = _read_page(f"{history}?around_seq={reply.seq}&limit=1").items
        assert placeholder.source_key == reply.source_key
        expected = "revision_pending" if source.harness == "meiva" else "offline"
        assert placeholder.body_state == expected
    _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    with page.expect_request(
        lambda request: request.url.startswith(history) and "through_seq=" in request.url,
        timeout=10_000,
    ):
        _publish(event_bus, AgentUpdated(agent_id=source.agent).model_dump_json())
    expect(locator).to_contain_text(source.reply, timeout=10_000)


def _publish(bus: EventBus, payload: str) -> None:
    recipients = bus.publish_best_effort_sync(payload, context="runtime_timeline_matrix")
    assert recipients is not None and recipients > 0


@contextmanager
def _withheld_source(source: MatrixTurn, reply: RuntimeEventV2) -> Generator[None]:
    with psycopg.connect(source.dsn, autocommit=True) as conn:
        if source.harness == "meiva":
            row = conn.execute(
                "SELECT checkpoint_id FROM agent_runtime_events WHERE agent_id=%s AND seq=%s",
                (source.agent, int(reply.seq)),
            ).fetchone()
            assert row is not None and isinstance(row[0], str)
            checkpoint = row[0]
            thread = str(source.agent)
            assert (
                conn.execute(
                    "UPDATE checkpoints SET thread_id=%s WHERE thread_id=%s AND checkpoint_id=%s",
                    (f"matrix-withheld-{thread}", thread, checkpoint),
                ).rowcount
                == 1
            )
            try:
                yield
            finally:
                assert (
                    conn.execute(
                        "UPDATE checkpoints SET thread_id=%s WHERE thread_id=%s AND checkpoint_id=%s",
                        (thread, f"matrix-withheld-{thread}", checkpoint),
                    ).rowcount
                    == 1
                )
            return
        row = conn.execute(
            "SELECT gateway_url FROM machines WHERE name=%s", (source.machine,)
        ).fetchone()
        assert row is not None and isinstance(row[0], str)
        _ = conn.execute("UPDATE machines SET gateway_url=NULL WHERE name=%s", (source.machine,))
        try:
            yield
        finally:
            _ = conn.execute(
                "UPDATE machines SET gateway_url=%s WHERE name=%s", (row[0], source.machine)
            )
