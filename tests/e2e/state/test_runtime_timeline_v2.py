import re
from collections.abc import Callable
from typing import cast

import psycopg
import pytest
from playwright.sync_api import Locator, Page, Request, Response, expect

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import key_bytes
from base.config import settings
from base.sessions.tests.poll_until import poll_until
from scripts.verify.scripted_reply import REPLY_TEXT
from tests.e2e._credentials import gateway_get, gateway_post
from tests.e2e.fixture_environment import E2EEnv
from tests.fixtures.gateway_config import post_spawn


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_native_timeline_catches_up_when_final_redis_hint_is_lost(
    e2e_env: E2EEnv, agent_host_proc: Callable[[], None]
) -> None:
    agent, page = e2e_env.agent_id, e2e_env.page
    history = f"{e2e_env.gateway_url}/api/agents/{agent}/timeline/v2"
    with psycopg.connect(settings.data_plane.db_url) as conn:
        stream_row = conn.execute(
            "SELECT epoch, active FROM agent_runtime_streams WHERE agent_id=%s",
            (agent,),
        ).fetchone()
    assert stream_row == (0, True)

    page.goto(e2e_env.agent_url)
    page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    page.fill('[data-testid="composer-input"]', "What is 1+2?")
    page.click('[data-testid="composer-send"]')
    page.wait_for_selector(f"text={REPLY_TEXT}", timeout=45_000)
    _assert_native_usage_settled(agent)

    public = gateway_get(history, timeout=5).json()
    assert public["active_context_id"] is not None
    assert any(item["kind"] == "reply" for item in public["items"])
    reply = next(
        item
        for item in public["items"]
        if item["kind"] == "reply" and item.get("body", {}).get("text") == REPLY_TEXT
    )
    assert key_bytes(reply["source_key"])
    key = source_key(agent, "test-probe", "lost-hint", "history_gap")
    with (
        page.expect_request(
            lambda request: "/timeline/v2?after_seq=" in request.url, timeout=10_000
        ),
        psycopg.connect(settings.data_plane.db_url) as conn,
    ):
        _ = conn.execute(
            """
            INSERT INTO agent_runtime_events
                (agent_id,seq,epoch,context_id,kind,source_key,semantic_digest,provenance,visible,
                 quote_eligible,started_at,ended_at,fact_code)
            SELECT agent_id,last_seq+1,epoch,context_id,'history_gap',%s,%s,'host',true,false,
                   '2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z',2
            FROM agent_runtime_streams WHERE agent_id=%s
            """,
            (key_bytes(key), bytes(32), agent),
        )
        _ = conn.execute(
            "UPDATE agent_runtime_streams SET last_seq=last_seq+1 WHERE agent_id=%s", (agent,)
        )
    page.wait_for_selector(f'[data-item-id="{key}"]', timeout=10_000)

    older = gateway_get(history + f"?before_seq={reply['seq']}&limit=1", timeout=5).json()
    assert int(older["scanned_through"]) < int(reply["seq"])
    around = gateway_get(history + f"?around_seq={reply['seq']}&limit=1", timeout=5).json()
    assert around["items"][0]["source_key"] == reply["source_key"]
    agent_host_proc()
    message = f"{e2e_env.gateway_url}/api/agents/{agent}/messages"
    _assert_quote(message, agent, reply["source_key"], reply["seq"])
    with page.expect_request(lambda request: "/timeline/v2?after_seq=" in request.url):
        old_client_send = gateway_post(
            message, json={"source": "user", "content": "Legacy writer input"}, timeout=5
        )
    assert old_client_send.status_code == 201, old_client_send.text
    page.wait_for_selector("text=Legacy writer input", timeout=45_000)
    agent_host_proc()
    page.reload()
    page.wait_for_selector("text=Legacy writer input", timeout=45_000)
    preserved = gateway_get(history + f"?around_seq={reply['seq']}&limit=1", timeout=5).json()
    assert preserved["items"][0]["source_key"] == reply["source_key"]
    _assert_legacy_input_indexed(history, reply["seq"])


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_first_message_activates_the_timeline_of_a_seat_without_history(
    e2e_env: E2EEnv,
) -> None:
    agent, page = e2e_env.agent_id, e2e_env.page
    history = f"{e2e_env.gateway_url}/api/agents/{agent}/timeline/v2"
    with psycopg.connect(settings.data_plane.db_url) as conn:
        removed = conn.execute(
            "DELETE FROM agent_runtime_streams WHERE agent_id=%s AND last_seq=0", (agent,)
        )
        assert removed.rowcount == 1

    initial = gateway_get(history, timeout=5)
    assert initial.status_code == 200, initial.text
    assert initial.json()["active_context_id"] is None and initial.json()["items"] == []

    page.goto(e2e_env.agent_url)
    notice = page.get_by_text(
        "Earlier history for this agent was not migrated to the new timeline.", exact=True
    )
    expect(notice).to_be_visible(timeout=15_000)
    page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    page.get_by_test_id("composer-input").fill("What is 1+2?")
    page.get_by_test_id("composer-send").click()
    expect(page.get_by_test_id("timeline-surface").get_by_text(REPLY_TEXT)).to_be_visible(
        timeout=45_000
    )
    expect(notice).to_have_count(0)

    updated = gateway_get(history, timeout=5).json()
    assert updated["active_context_id"] is not None
    (reply,) = [
        item
        for item in updated["items"]
        if item["kind"] == "reply" and item.get("body", {}).get("text") == REPLY_TEXT
    ]
    assert reply["source_identity"]["message_id"]
    assert reply["source_identity"]["block_idx"] >= 0


def _assert_native_usage_settled(agent: int) -> None:
    def settled() -> tuple[bool, object]:
        with psycopg.connect(settings.data_plane.db_url) as conn:
            current = conn.execute(
                """
                SELECT c.last_no, c.contiguous_acked, count(l.call_id)
                FROM agent_runtime_effect_cursors c
                JOIN agent_runtime_effects e USING (agent_id, kind)
                LEFT JOIN llm_usage_ledger l ON l.call_id=e.business_key AND l.agent_id=e.agent_id
                WHERE c.agent_id=%s AND c.kind='usage'
                GROUP BY c.last_no,c.contiguous_acked
                """,
                (agent,),
            ).fetchone()
        return current == (2, 2, 2), current

    poll_until(
        settled,
        timeout=45,
        interval=0.2,
        what="two Native checkpoint calls acked by the usage worker",
    )


def _assert_quote(message: str, agent: int, key: str, seq: str) -> None:
    missing_source = gateway_post(
        message,
        json={
            "source": "user",
            "content": "Follow-up",
            "quote_v2": {
                "source_key": source_key(agent, "test-probe", "missing-quote-source", "reply"),
                "seq": seq,
                "selection": REPLY_TEXT,
            },
        },
        timeout=5,
    )
    assert missing_source.status_code == 422
    wrong_seq = gateway_post(
        message,
        json={
            "source": "user",
            "content": "Follow-up",
            "quote_v2": {
                "source_key": key,
                "seq": str(int(seq) + 999),
                "selection": REPLY_TEXT,
            },
        },
        timeout=5,
    )
    assert wrong_seq.status_code == 422
    rendered_selection = "clipboard_read returns a JSON envelope"
    accepted = gateway_post(
        message,
        json={
            "source": "user",
            "content": "Follow-up",
            "quote_v2": {
                "source_key": key,
                "seq": seq,
                "selection": rendered_selection,
            },
        },
        timeout=5,
    )
    assert accepted.status_code == 201, accepted.text
    inbound_id = cast(dict[str, int], accepted.json())["inbound_id"]
    with psycopg.connect(settings.data_plane.db_url) as conn:
        row = conn.execute(
            "SELECT payload->'quote' FROM inbound_messages WHERE id=%s",
            (inbound_id,),
        ).fetchone()
    assert row is not None
    persisted = cast(dict[str, object], row[0])
    assert persisted["text"] == rendered_selection
    assert persisted["author"] == "Agent"
    assert persisted["source_seq"] == seq
    assert persisted["source_item_id"] == key


def _assert_legacy_input_indexed(history: str, seq: str) -> None:
    tail = gateway_get(history + f"?after_seq={seq}", timeout=5).json()
    assert int(tail["head_seq"]) > int(seq)
    assert any(
        item["kind"] == "input" and item["body"] and item["body"]["text"] == "Legacy writer input"
        for item in tail["items"]
    )


def _assert_v2_stream_active(agent_id: int) -> None:
    with psycopg.connect(settings.data_plane.db_url) as conn:
        row = conn.execute(
            "SELECT epoch, active FROM agent_runtime_streams WHERE agent_id=%s",
            (agent_id,),
        ).fetchone()
    assert row == (0, True)


def _sidebar_row(page: Page, agent_id: int) -> Locator:
    return page.locator("li.agent-row-item").get_by_role(
        "button", name=re.compile(rf"^#{agent_id}\b")
    )


def _wait_agent_idle(gateway_url: str, agent_id: int, page: Page) -> None:
    def is_idle() -> tuple[bool, object]:
        page.wait_for_timeout(100)
        row = cast(
            dict[str, object], gateway_get(f"{gateway_url}/api/agents/{agent_id}", timeout=5).json()
        )
        return row["status"] == "idling", row["status"]

    poll_until(is_idle, timeout=45, interval=0.1, what=f"agent {agent_id} to settle idle")


def _wait_background_turn_synced(gateway_url: str, agent_id: int, page: Page, prompt: str) -> None:
    history_url = f"{gateway_url}/api/agents/{agent_id}/timeline/v2"
    last_synced_seq = {"value": 0}

    def track_bg_sync(response: Response) -> None:
        if f"/api/agents/{agent_id}/timeline/v2?after_seq=" in response.url and response.ok:
            payload = cast(dict[str, object], response.json())
            scanned = int(str(payload["scanned_through"]))
            last_synced_seq["value"] = max(last_synced_seq["value"], scanned)

    page.on("response", track_bg_sync)
    sent = gateway_post(
        f"{gateway_url}/api/agents/{agent_id}/messages",
        json={"source": "user", "content": prompt},
        timeout=5,
    )
    assert sent.status_code == 201, sent.text

    def settled_and_synced() -> tuple[bool, object]:
        page.wait_for_timeout(150)
        agent_row = cast(
            dict[str, object],
            gateway_get(f"{gateway_url}/api/agents/{agent_id}", timeout=5).json(),
        )
        page_data = cast(dict[str, object], gateway_get(history_url, timeout=5).json())
        items = cast(list[dict[str, object]], page_data["items"])
        has_reply = any(
            item["kind"] == "reply"
            and isinstance(item.get("body"), dict)
            and cast(dict[str, object], item["body"]).get("text") == REPLY_TEXT
            for item in items
        )
        head_seq = int(str(page_data["head_seq"]))
        done = (
            agent_row["status"] == "idling" and has_reply and last_synced_seq["value"] >= head_seq
        )
        return done, (agent_row["status"], has_reply, last_synced_seq["value"], head_seq)

    poll_until(
        settled_and_synced,
        timeout=45,
        interval=0.1,
        what=f"background agent {agent_id} turn to finish and sync incrementally",
    )
    page.wait_for_timeout(300)


def _switch_during_prewarm(page: Page, prior_id: int, agent_id: int, *, times_out: bool) -> None:
    page.evaluate(
        """({ id, timeout }) => {
          const surface = document.querySelector('[data-testid="timeline-surface"]');
          const oldColumn = surface.querySelector('[data-timeline-column]');
          const dock = surface.querySelector('[data-testid="composer-dock-slot"]');
          const state = {
            hidden: 0, spinner: 0, firstSelection: null, loadingAfterMs: null, mismatch: null,
          };
          let active = true;
          const sample = () => {
            const col = surface.querySelector('[data-timeline-column]');
            const spinner = surface.querySelector('[data-testid="cold-load-spinner"]');
            if (col && getComputedStyle(col).visibility === 'hidden') state.hidden += 1;
            if (spinner) state.spinner += 1;
            const title = surface.querySelector('header .truncate')?.textContent;
            const titleId = title?.match(/^Agent #([0-9]+)/)?.[1];
            const timelineId = col?.dataset.threadKey;
            const inspectorId = document.querySelector('[data-testid="shared-inspector"]')?.dataset.agentId;
            if (!state.mismatch && (!titleId || titleId !== timelineId || titleId !== inspectorId)) {
              state.mismatch = { titleId, timelineId, inspectorId };
            }
            if (!state.firstSelection) {
              const row = document.querySelector('.agent-row-pill-active button');
              const rowLabel = row?.querySelector('.truncate')?.textContent;
              if (rowLabel === '#' + id || rowLabel?.startsWith('#' + id + ' ·')) {
                state.firstSelection = {
                  at: performance.now(),
                  oldVisible: col === oldColumn && getComputedStyle(col).visibility === 'visible',
                  titleId,
                  composerInert: dock.inert,
                  loading: Boolean(spinner),
                };
                if (!timeout) window.__prewarmGate.release();
              }
            }
            if (spinner && state.firstSelection && state.loadingAfterMs === null) {
              state.loadingAfterMs = performance.now() - state.firstSelection.at;
            }
          };
          const observer = new MutationObserver(sample);
          observer.observe(document.body, {
            subtree: true, childList: true, characterData: true, attributes: true,
            attributeFilter: ['class', 'style', 'data-testid', 'data-thread-key', 'data-agent-id', 'inert'],
          });
          const tick = () => {
            if (!active) return;
            sample();
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
          window.__prewarmTransition = state;
          window.__stopFlashProbe = () => {
            active = false;
            observer.disconnect();
            return { hidden: state.hidden, spinner: state.spinner };
          };
        }""",
        {"id": agent_id, "timeout": times_out},
    )

    _sidebar_row(page, agent_id).click()
    _ = page.wait_for_function("() => window.__prewarmTransition.firstSelection !== null")
    first = cast(
        dict[str, str | bool | float],
        page.evaluate("() => window.__prewarmTransition.firstSelection"),
    )
    assert first["titleId"] == str(prior_id), first
    assert first["oldVisible"] and first["composerInert"] and not first["loading"], first

    if times_out:
        expect(page.get_by_test_id("cold-load-ring")).to_be_visible(timeout=5_000)
        loading_after_ms = cast(
            float | None, page.evaluate("() => window.__prewarmTransition.loadingAfterMs")
        )
        assert loading_after_ms is not None and loading_after_ms >= 250, loading_after_ms
        expect(page.get_by_text("First prompt on A", exact=True)).to_have_count(0)
        page.evaluate("() => window.__prewarmGate.release()")

    expect(page.get_by_text("First prompt on A", exact=True)).to_have_count(0)
    expect(page.get_by_test_id("cold-load-ring")).to_have_count(0)
    expect(page.get_by_test_id("shared-inspector")).to_have_attribute(
        "data-agent-id", str(agent_id)
    )
    expect(page.get_by_test_id("composer-dock-slot")).not_to_have_attribute("inert", "")


def _assert_switch_frames(page: Page, *, times_out: bool) -> None:
    flash_counts = cast(dict[str, int], page.evaluate("() => window.__stopFlashProbe()"))
    mismatch = cast(
        dict[str, str] | None, page.evaluate("() => window.__prewarmTransition.mismatch")
    )
    assert mismatch is None, f"Conversation ownership differed within a frame: {mismatch}"
    if not times_out:
        assert flash_counts == {"hidden": 0, "spinner": 0}, (
            f"Expected 0 hidden/spinner frames on early V2 A->B->A switch, got {flash_counts}"
        )


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
@pytest.mark.parametrize("prewarm_times_out", [False, True], ids=["early-click", "prewarm-timeout"])
def test_visible_v2_agents_switch_with_zero_http_and_live_background_updates(
    e2e_env: E2EEnv,
    prewarm_times_out: bool,
) -> None:
    page = e2e_env.page
    agent_a = e2e_env.agent_id
    resp = post_spawn(e2e_env.gateway_url, {"spawner": "user"}, timeout=30.0)
    _ = resp.raise_for_status()
    agent_b = cast(dict[str, int], resp.json())["id"]
    _assert_v2_stream_active(agent_a)
    _assert_v2_stream_active(agent_b)
    page.set_viewport_size({"width": 1440, "height": 900})

    _ = page.add_init_script(
        f'(() => {{ const path = "/api/agents/{agent_b}/timeline/v2";'
        """const json = Response.prototype.json;
          const gate = { held: false };
          const opened = new Promise((resolve) => { gate.release = resolve; });
          window.__prewarmGate = gate;
          Response.prototype.json = async function (...args) {
            if (!gate.held && this.ok && this.url && new URL(this.url).pathname === path
                && new URL(this.url).search === "") {
              gate.held = true;
              await opened;
            }
            return json.apply(this, args);
          };
        })()"""
    )

    stream_urls: list[str] = []
    timeline_urls: list[str] = []

    def record(request: Request) -> None:
        if "/api/stream?" in request.url:
            stream_urls.append(request.url)
        if "/timeline/v2" in request.url:
            timeline_urls.append(request.url)

    page.on("request", record)

    with page.expect_response(
        lambda r: r.url.endswith(f"/api/agents/{agent_b}/timeline/v2") and r.ok,
        timeout=20_000,
    ):
        _ = page.goto(e2e_env.agent_url)
    _ = page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    expect(_sidebar_row(page, agent_b)).to_be_visible(timeout=15_000)

    assert any("visible=true" in url and "timeline=2" in url for url in stream_urls), stream_urls

    page.fill('[data-testid="composer-input"]', "First prompt on A")
    page.click('[data-testid="composer-send"]')
    expect(page.get_by_text(REPLY_TEXT, exact=True)).to_be_visible(timeout=45_000)
    _wait_agent_idle(e2e_env.gateway_url, agent_a, page)
    inspector = page.get_by_test_id("open-inspector")
    if inspector.get_attribute("aria-pressed") == "false":
        inspector.click()
    expect(page.get_by_test_id("shared-inspector")).to_have_attribute("data-agent-id", str(agent_a))
    _ = page.wait_for_function("() => window.__prewarmGate.held")
    stream_urls.clear()
    timeline_urls.clear()

    _switch_during_prewarm(page, agent_a, agent_b, times_out=prewarm_times_out)
    _sidebar_row(page, agent_a).click()
    expect(page.get_by_text(REPLY_TEXT, exact=True)).to_be_visible(timeout=10_000)

    _assert_switch_frames(page, times_out=prewarm_times_out)

    assert timeline_urls == [], (
        f"Expected 0 /timeline/v2 requests on hot switch, got {timeline_urls}"
    )
    assert stream_urls == [], f"Expected 0 /api/stream reconnects on hot switch, got {stream_urls}"

    bg_prompt = "Background update for B"
    _wait_background_turn_synced(e2e_env.gateway_url, agent_b, page, bg_prompt)

    stream_urls.clear()
    timeline_urls.clear()

    _sidebar_row(page, agent_b).click()
    expect(page.get_by_text(bg_prompt, exact=True)).to_be_visible(timeout=10_000)
    expect(page.get_by_text(REPLY_TEXT, exact=True)).to_be_visible(timeout=10_000)
    assert timeline_urls == [], (
        f"Expected 0 /timeline/v2 requests on switch back, got {timeline_urls}"
    )
    assert stream_urls == [], f"Expected 0 /api/stream reconnects on switch back, got {stream_urls}"
