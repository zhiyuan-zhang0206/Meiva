import os
import re
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from playwright.sync_api import Browser, Page, expect
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.ownership.hosted import settle_hosted_runtime
from base.api_contracts.runtime_event import (
    EXECUTION_FAULT_REASON,
    RuntimeEventV2,
    RuntimeFaultBody,
    RuntimeInputBody,
    RuntimeReplyBody,
)
from base.config import settings
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.projection import AgentUpdated
from base.host.proc import run_bounded
from base.paths import meiva_home
from base.sessions.tests.poll_until import poll_until
from services.agent_runner.agent_host.tests.runtime_timeline_fixture import (
    MatrixTurn,
    Runtime,
    in_runtime_loop,
)
from tests.e2e._credentials import current_credentials, gateway_get, gateway_post, gateway_put
from tests.e2e._ports import GATEWAY_URL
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
@pytest.mark.parametrize("ops_proc", ["isolated-provider-home"], indirect=True)
@pytest.mark.parametrize("late_record", [False, True], ids=["before-crash", "after-crash"])
def test_external_turn_crash_retains_a_safe_error_card_across_refresh(
    e2e_env: E2EEnv,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    tmp_path: Path,
    late_record: bool,
    playwright_browser: Browser,
) -> None:
    page = e2e_env.page
    page.set_viewport_size({"width": 1440, "height": 950})
    source = MatrixTurn.prepare(
        Database.from_settings(gate=database_gate),
        settings.data_plane.db_url,
        e2e_env.agent_id,
        "claude_code",
        meiva_home(),
    )
    turn = in_runtime_loop(source.start(seal_input=True))
    history = f"{e2e_env.gateway_url}/api/agents/{source.agent}/timeline/v2"
    _ = page.goto(e2e_env.agent_url)
    _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    assert _read_page(history).active_turn_id == turn.first.turn_id

    private = (
        "SELECT secret FROM internal_table",
        "/private/example/session.json",
        "token=preview-secret",
    )
    error = RuntimeError(" ".join(private))
    with pytest.raises(RuntimeError) as raised:
        in_runtime_loop(turn.crash_external(event_bus, error, late_record=late_record))
    assert raised.value is error
    durable = _read_page(history)
    assert all(fragment not in durable.model_dump_json() for fragment in private)
    fault, work_keys = _assert_failed_work(durable, turn.first.turn_id, late_record=late_record)
    expect(page.get_by_text("Matrix input", exact=True)).to_be_visible(timeout=15_000)
    _capture_crash_card(page, fault.source_key, work_keys, tmp_path / "external-crash.png")
    _ = page.reload(wait_until="domcontentloaded")
    expect(page.get_by_text("Matrix input", exact=True)).to_be_visible(timeout=15_000)
    _capture_crash_card(page, fault.source_key, work_keys, tmp_path / "external-crash-reloaded.png")
    with playwright_browser.new_context(storage_state=page.context.storage_state()) as context:
        reopened = context.new_page()
        _ = reopened.goto(e2e_env.agent_url)
        _capture_crash_card(
            reopened, fault.source_key, work_keys, tmp_path / "external-crash-reopened.png"
        )

    if late_record:
        _assert_crash_cursors(history, durable, fault)
        _assert_cli_crash_order(source, durable)


def _assert_crash_cursors(history: str, durable: "_ReadPage", fault: RuntimeEventV2) -> None:
    scanned = fault.seq
    recovered: list[RuntimeEventV2] = []
    for expected in range(int(scanned) + 1, int(durable.scanned_through) + 1):
        delta = _read_page(f"{history}?after_seq={scanned}&limit=1")
        assert delta.scanned_through == str(expected)
        recovered.extend(delta.items)
        scanned = delta.scanned_through
    assert [row.kind for row in recovered] == ["reasoning", "tool_call"]
    assert _read_page(f"{history}?after_seq={scanned}").items == []

    tail = _read_page(f"{history}?limit=1")
    older = _read_page(f"{history}?before_seq={tail.older_before_seq}")
    combined = sorted(older.items + tail.items, key=lambda row: row.display_key or "")
    assert [row.seq for row in combined] == [row.seq for row in durable.items]


def _assert_cli_crash_order(source: MatrixTurn, durable: "_ReadPage") -> None:
    agent = str(source.agent)
    expected = [(item.kind, item.seq) for item in durable.items]
    current = _cli_timeline(agent)
    assert [(item.kind, item.seq) for item in current.items] == expected

    with psycopg.connect(source.dsn) as conn:
        _ = conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=clock_timestamp() "
            "WHERE agent_id=%s AND seq=0",
            (source.agent,),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,1,'meiva','user')",
            (source.agent,),
        )
        _ = conn.execute(
            "UPDATE agent_runtime_streams SET epoch=1, context_id=gen_random_uuid() WHERE agent_id=%s",
            (source.agent,),
        )

    previous = _cli_timeline(agent, "--epoch", "previous")
    assert previous.active_epoch == 1
    assert [(item.kind, item.seq) for item in previous.items] == expected


def _assert_failed_work(
    durable: "_ReadPage", turn_id: str | None, *, late_record: bool
) -> tuple[RuntimeEventV2, tuple[str, ...]]:
    (fault,) = [event for event in durable.items if event.kind == "fault"]
    assert fault.turn_id == turn_id
    assert fault.body == RuntimeFaultBody(
        code="execution", status="failed", reason=EXECUTION_FAULT_REASON
    )
    members = [
        event
        for event in durable.items
        if event.turn_id == turn_id
        and event.kind in {"reasoning", "tool_call", "turn_ended", "fault"}
    ]
    assert [item.kind for item in members] == ["reasoning", "tool_call", "turn_ended", "fault"]
    work = members[:2]
    for item in work:
        assert (int(item.seq) > int(fault.seq)) == late_record
        assert item.body is not None, item
    return fault, tuple(item.source_key for item in work)


def _capture_crash_card(
    page: Page, source_key: str, work_keys: tuple[str, ...], path: Path
) -> None:
    work = page.locator(f'[data-turn-member-ids*="{source_key}"]')
    work_toggle = work.get_by_test_id("turn-toggle")
    expect(work_toggle).to_be_visible(timeout=15_000)
    members_in_order = re.compile(".*".join(map(re.escape, (*work_keys, source_key))))
    expect(work).to_have_attribute("data-turn-member-ids", members_in_order, timeout=15_000)
    if work_toggle.get_attribute("aria-expanded") == "false":
        work_toggle.click()
    error_toggle = work.get_by_test_id("card-toggle").filter(has_text="Error")
    if error_toggle.get_attribute("data-expanded") == "false":
        error_toggle.click()
    expect(work.get_by_test_id("marker-error")).to_have_text(f"[error] {EXECUTION_FAULT_REASON}")
    _ = page.screenshot(path=path)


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
    if first.block_id is not None and not first.block_id.startswith("live_"):
        assert reply.block_id == first.block_id


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
@pytest.mark.parametrize("ops_proc", ["isolated-provider-home"], indirect=True)
def test_switch_note_command_reads_the_departing_harness(
    spawned_agent: int, database_gate: ProcessDbGate, event_bus: EventBus
) -> None:
    agent = spawned_agent
    source = MatrixTurn.prepare(
        Database.from_settings(gate=database_gate),
        settings.data_plane.db_url,
        agent,
        "codex",
        meiva_home(),
    )
    turn = in_runtime_loop(source.start())

    async def finish_departing_turn() -> None:
        await turn.confirm()
        async with AsyncConnectionPool(source.dsn, min_size=0, max_size=2, open=False) as pool:
            assert await settle_hosted_runtime(pool, turn.owner, bus=event_bus)

    in_runtime_loop(finish_departing_turn())
    response = gateway_post(
        f"{GATEWAY_URL}/api/agents/{agent}/restart",
        json={
            "message": "Continue on the native harness",
            "source": "user",
            "config_overlay": {
                "harness": "meiva",
                "llm_model": "deepseek-flash",
                "reasoning_effort": "max",
            },
        },
    )
    assert response.is_success, response.text

    command = f"meiva agents timeline {agent} --epoch previous --limit 50"

    def switched() -> tuple[bool, object]:
        with psycopg.connect(source.dsn) as conn:
            row = conn.execute(
                "SELECT a.harness,s.epoch,m.content FROM agents_meta a "
                "JOIN agent_runtime_streams s ON s.agent_id=a.id "
                "JOIN inbound_messages m ON m.agent_id=a.id "
                "WHERE a.id=%s AND m.kind='system_note' AND starts_with(m.content,%s)",
                (agent, "[Harness switched"),
            ).fetchone()
        return bool(row and row[:2] == ("meiva", 1) and command in row[2]), row

    poll_until(switched, what="host commits the switch and queues the CLI command")

    page = _cli_timeline(str(agent), "--epoch", "previous", "--limit", "50")
    assert page.active_epoch == 1
    assert {item.epoch for item in page.items} == {0}
    assert any(
        isinstance(item.body, RuntimeInputBody) and item.body.text == "Matrix input"
        for item in page.items
    )
    assert any(
        isinstance(item.body, RuntimeReplyBody) and item.body.text == source.reply
        for item in page.items
    )


def _cli_timeline(*args: str) -> "_ReadPage":
    env = {
        **os.environ,
        "MEIVA_PROCESS_PROFILE": "gateway",
        "MEIVA_API_TOKEN": current_credentials().secret,
    }
    result = run_bounded(
        [sys.executable, "-I", "-m", "cli", "agents", "timeline", *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return _ReadPage.model_validate_json(result.stdout)


class _ReadPage(BaseModel):
    active_epoch: int | None
    active_context_id: str | None
    active_turn_id: str | None
    scanned_through: str
    older_before_seq: str | None
    items: list[RuntimeEventV2]


def _read_page(history: str) -> _ReadPage:
    response = gateway_get(history)
    _ = response.raise_for_status()
    payload = _ReadPage.model_validate_json(response.content)
    assert payload.active_context_id is not None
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


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
@pytest.mark.parametrize("ops_proc", ["isolated-provider-home"], indirect=True, ids=["isolated"])
def test_antigravity_live_mid_turn_streaming_reload_and_seal_transition(
    e2e_env: E2EEnv, database_gate: ProcessDbGate, event_bus: EventBus
) -> None:
    from uuid import uuid4

    page = e2e_env.page
    source = MatrixTurn.prepare(
        Database.from_settings(gate=database_gate),
        settings.data_plane.db_url,
        e2e_env.agent_id,
        "antigravity",
        meiva_home(),
    )
    turn = in_runtime_loop(source.start())
    in_runtime_loop(turn.confirm())
    history = f"{e2e_env.gateway_url}/api/agents/{source.agent}/timeline/v2"
    assert (
        gateway_put(
            f"{e2e_env.gateway_url}/api/settings/display.expand_working_block", json={"value": True}
        ).status_code
        == 200
    )
    _ = page.add_init_script(_DRAFT_MONITOR)
    with page.expect_response(
        lambda response: response.url.startswith(history + "?after_seq="), timeout=15_000
    ) as baseline:
        _ = page.goto(e2e_env.agent_url)
    assert baseline.value.ok
    _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    expect(page.locator("html")).to_have_attribute("data-matrix-head-agent", str(source.agent))

    live_input = "Live mid-turn user prompt"
    live_thought = "Checking workspace files live"
    live_cmd = "echo live-streaming-ok"
    live_out = "live-streaming-ok"
    live_reply = "Mid-turn streaming reply"
    bridge_turn = f"e2e-live-{uuid4().hex[:8]}"

    with psycopg.connect(source.dsn, autocommit=True) as conn:
        row = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'user', 'claimed', '2026-11-30T12:00:00+00:00', '2026-11-30T12:00:00+00:00') RETURNING id",
            (source.agent, live_input),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        input_key = f"inbound-{row[0]}"

    published = in_runtime_loop(
        turn.stream_mid_turn_live(
            event_bus,
            bridge_turn=bridge_turn,
            input_key=input_key,
            thought=live_thought,
            command=live_cmd,
            output=live_out,
            reply=live_reply,
        )
    )
    assert published

    with page.expect_response(lambda response: response.url.startswith(history), timeout=15_000):
        _ = page.reload()
    _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    expect(page.get_by_text(live_input, exact=True)).to_be_visible(timeout=10_000)
    expect(page.get_by_text(live_reply, exact=True)).to_be_visible(timeout=10_000)
    expect(page.get_by_text("1 pending", exact=False)).to_have_count(0)
    assert _read_page(history).active_turn_id is not None

    confirmed_reply = in_runtime_loop(
        turn.seal_and_close_live(
            event_bus, bridge_turn=bridge_turn, input_key=input_key, input_text=live_input
        )
    )
    with page.expect_response(lambda response: response.url.startswith(history), timeout=15_000):
        _ = page.reload()
    expect(page.get_by_text(live_input, exact=True)).to_have_count(1, timeout=10_000)
    assert _read_page(history).active_turn_id is None
    page.get_by_test_id("turn-toggle").last.click(timeout=10_000)
    expect(page.get_by_text(confirmed_reply, exact=True)).to_be_visible(timeout=10_000)
    expect(page.get_by_text(live_reply, exact=True)).to_have_count(0)
