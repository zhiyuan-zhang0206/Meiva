from __future__ import annotations

import json
import os
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Request
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from base.api_contracts.agent_contract import AgentStatus
from base.db import Database
from tests.e2e._credentials import gateway_get
from tests.e2e._db import enqueue_compact_history_fixture, wait_for_status
from tests.e2e.fakes.scenarios.compact_transition import (
    BETWEEN_REPLY,
    BETWEEN_TAIL,
    FIRST_NARRATION,
    FIRST_REPLY,
    FIRST_TAIL,
    SECOND_NARRATION,
)
from tests.e2e.fixture_environment import E2EEnv


@pytest.fixture
def transition_env(e2e_process_env: None, request: pytest.FixtureRequest) -> Iterator[E2EEnv]:
    env_path = Path(os.environ["MEIVA_HOME"]) / ".env"
    original = env_path.read_text()
    lines = [
        line
        for line in original.splitlines()
        if not line.startswith("MEIVA_TIMELINE_COMPACT_HISTORY=")
    ]
    env_path.write_text("\n".join([*lines, "MEIVA_TIMELINE_COMPACT_HISTORY=-1"]) + "\n")
    try:
        yield request.getfixturevalue("e2e_env")
    finally:
        env_path.write_text(original)


_FRAMES_JS = """
(() => {
  const root = document.querySelector('[role="log"]');
  if (!root) throw new Error('timeline missing');
  const frames = [];
  const state = { phase: 'idle', frames, active: true };
  const viewport = root.closest('[data-slot="scroll-area-viewport"]');
  if (!viewport) throw new Error('timeline viewport missing');
  state.placeReply = (text) => {
    const row = [...root.querySelectorAll('[data-item-id]')].reverse()
      .find((node) => node.textContent?.includes(text));
    if (!row) throw new Error('reply missing: ' + text);
    const top = row.getBoundingClientRect().top - viewport.getBoundingClientRect().top + viewport.scrollTop;
    viewport.scrollTop = Math.max(0, top - viewport.clientHeight / 2);
    viewport.dispatchEvent(new Event('scroll'));
    return { top: row.getBoundingClientRect().top, scrollTop: viewport.scrollTop,
      distanceFromBottom: viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop };
  };
  state.replyTop = (text) => {
    const row = [...root.querySelectorAll('[data-item-id]')].reverse()
      .find((node) => node.textContent?.includes(text));
    return row?.getBoundingClientRect().top ?? null;
  };
  function sample() {
    const text = root.textContent ?? '';
    const rows = [...root.querySelectorAll('[data-display-rank]')];
    frames.push({ frameIndex: frames.length, phase: state.phase,
      rootConnected: root.isConnected,
      first: text.includes('TRANSITION_FIRST_REPLY'),
      between: text.includes('TRANSITION_BETWEEN_REPLY'),
      firstTop: state.replyTop('TRANSITION_FIRST_REPLY'),
      betweenTop: state.replyTop('TRANSITION_BETWEEN_REPLY'),
      firstNarration: text.includes('TRANSITION_FIRST_NARRATION'),
      secondNarration: text.includes('TRANSITION_SECOND_NARRATION'),
      ranks: [...new Set(rows.map((node) => node.getAttribute('data-display-rank')))],
      items: rows.map((node) => ({
        id: node.getAttribute('data-item-id'),
        source: node.getAttribute('data-timeline-source'),
        rank: node.getAttribute('data-display-rank'),
      })) });
    if (state.active) requestAnimationFrame(sample);
  }
  window.__compactTransitionFrames = state;
  requestAnimationFrame(sample);
})();
"""


def _send(env: E2EEnv, message: str, reply: str) -> None:
    env.page.fill('[data-testid="composer-input"]', message)
    env.page.click('[data-testid="composer-send"]')
    env.page.get_by_test_id("timeline-surface").get_by_text(reply, exact=False).wait_for(
        timeout=30_000
    )
    wait_for_status(env.agent_id, AgentStatus.IDLING.value)


def _compact(env: E2EEnv, narration: str, *, database: Database) -> None:
    enqueue_compact_history_fixture(env.agent_id, database=database)
    env.page.get_by_test_id("timeline-surface").get_by_text(narration, exact=False).wait_for(
        timeout=45_000
    )
    wait_for_status(env.agent_id, AgentStatus.IDLING.value)


def _prepare_history_view(e2e_env: E2EEnv, *, database: Database) -> list[str]:
    with database.connect() as conn, conn.transaction():
        _ = conn.execute(
            "DELETE FROM agent_runtime_streams WHERE agent_id = %s", (e2e_env.agent_id,)
        )
    config = gateway_get(f"{e2e_env.gateway_url}/api/config", timeout=30.0)
    config.raise_for_status()
    depth = next(
        field for field in config.json()["fields"] if field["name"] == "timeline_compact_history"
    )
    assert depth["current_value"] == -1

    before_requests: list[str] = []

    def record_history_request(request: Request) -> None:
        url = request.url
        parsed = urlparse(url)
        if parsed.path.endswith("/timeline") and "before" in parse_qs(parsed.query):
            before_requests.append(url)

    e2e_env.page.on("request", record_history_request)
    e2e_env.page.goto(e2e_env.agent_url)
    e2e_env.page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    return before_requests


def _place_nonsticky_reply(env: E2EEnv, reply: str) -> dict[str, Any]:
    # meiva:note
    # Rows below the viewport are virtualized spacers at their ESTIMATED height,
    # so a target computed against them can exceed the real maximum and clamp to
    # the bottom. Materialize the tail before centering the reply; where a send
    # leaves the viewport is not this helper's subject.
    # meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
    env.page.evaluate("""() => {
      const viewport = document.querySelector('[role="log"]').closest('[data-slot="scroll-area-viewport"]');
      viewport.scrollTop = viewport.scrollHeight;
      viewport.dispatchEvent(new Event('scroll'));
    }""")
    env.page.wait_for_timeout(300)
    position: dict[str, Any] = env.page.evaluate(
        "reply => window.__compactTransitionFrames.placeReply(reply)", reply
    )
    assert position["distanceFromBottom"] > 200, position
    return position


# meiva:note
# A settle that never lands and a timeline that is no longer there look identical from a bare
# timeout. 2026-11-08 the deep-history case's anchor loop (#8652) had replaced the timeline with
# the section ErrorBoundary, and this wait reported only "Timeout 30000ms exceeded". Reading the
# layer costs one evaluate and says whether the boundary took over, whether the ranks are empty,
# or whether the buffer marker is simply still up.
_SETTLE_SNAPSHOT_JS = """(expected) => {
  const ranks = [...new Set([...document.querySelectorAll('[data-display-rank]')]
    .map((node) => node.dataset.displayRank))];
  const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
  return {
    expected,
    ranks,
    rankJoin: ranks.join(','),
    bufferPresent: Boolean(document.querySelector('[data-timeline-source=buffer]')),
    boundaryTakenOver: (document.body.innerText || '').includes('Something went wrong'),
    timelinePresent: Boolean(document.querySelector('[role=log]')),
    rows: document.querySelectorAll('[data-item-id]').length,
    scrollTop: viewport ? Math.round(viewport.scrollTop) : null,
    scrollHeight: viewport ? Math.round(viewport.scrollHeight) : null,
  };
}"""


def _assert_settled_anchor(env: E2EEnv, ranks: str, reply: str, position: dict[str, Any]) -> None:
    try:
        env.page.wait_for_function(
            "expected => [...new Set([...document.querySelectorAll('[data-display-rank]')]"
            ".map(node => node.dataset.displayRank))].join(',') === expected && "
            "!document.querySelector('[data-timeline-source=buffer]')",
            arg=ranks,
            timeout=30_000,
        )
    except PlaywrightTimeoutError:
        raise AssertionError(
            (
                "the compacted history never settled to the expected ranks",
                env.page.evaluate(_SETTLE_SNAPSHOT_JS, ranks),
            )
        ) from None
    top = env.page.evaluate("reply => window.__compactTransitionFrames.replyTop(reply)", reply)
    assert top is not None
    assert abs(top - position["top"]) < 4, (position, top)


def _assert_phase_frames(
    frames: list[dict[str, Any]],
    phase: str,
    narration_key: str,
    visible_keys: tuple[str, ...],
    top_key: str,
    position: dict[str, Any],
) -> None:
    sampled = [frame for frame in frames if frame["phase"] == phase]
    assert any(frame[narration_key] for frame in sampled), sampled
    for frame in sampled:
        assert all(frame[key] for key in visible_keys), frame
        assert abs(frame[top_key] - position["top"]) < 4, frame


def _assert_retained_frames(
    frames: list[dict[str, Any]],
    first_position: dict[str, Any],
    between_position: dict[str, Any],
    before_requests: list[str],
) -> None:
    _assert_phase_frames(frames, "first", "firstNarration", ("first",), "firstTop", first_position)
    _assert_phase_frames(
        frames, "second", "secondNarration", ("first", "between"), "betweenTop", between_position
    )
    assert frames[-1]["ranks"] == ["2", "1", "0"]
    assert before_requests


def _save_frame_failure(env: E2EEnv, error: Exception) -> None:
    frames: list[dict[str, Any]] = env.page.evaluate(
        "() => { const state = window.__compactTransitionFrames; state.active = false; return state.frames; }"
    )
    failed_frame = next(
        (
            stack.f_locals.get("frame")
            for stack, _ in traceback.walk_tb(error.__traceback__)
            if stack.f_code is _assert_phase_frames.__code__
        ),
        None,
    )
    failed_index = next(
        (index for index, frame in enumerate(frames) if frame == failed_frame), None
    )
    log_dir = Path(__file__).resolve().parents[3] / "tmp" / "e2e-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"compact-transition-frames-{os.getpid()}-{env.agent_id}.json"
    path.write_text(
        json.dumps(
            {
                "failure": repr(error),
                "failedFrameIndex": failed_index,
                "surroundingFrames": (
                    frames[max(0, failed_index - 2) : failed_index + 3]
                    if failed_index is not None
                    else []
                ),
                "frames": frames,
            },
            indent=2,
        )
        + "\n"
    )
    error.add_note(f"Compact transition frame recording: {path}")


@pytest.mark.scenario("tests.e2e.fakes.scenarios.compact_transition:build")
def test_two_compact_painted_history_transition(transition_env: E2EEnv, database: Database) -> None:
    env = transition_env
    before_requests = _prepare_history_view(env, database=database)
    _send(env, "first message", FIRST_REPLY)
    _send(env, "first tail message", FIRST_TAIL)
    env.page.evaluate(_FRAMES_JS)
    try:
        first_position = _place_nonsticky_reply(env, FIRST_REPLY)
        env.page.evaluate("window.__compactTransitionFrames.phase = 'first'")
        _compact(env, FIRST_NARRATION, database=database)
        _assert_settled_anchor(env, "1,0", FIRST_REPLY, first_position)
        env.page.evaluate("window.__compactTransitionFrames.phase = 'between'")
        _send(env, "between message", BETWEEN_REPLY)
        _send(env, "between tail message", BETWEEN_TAIL)
        between_position = _place_nonsticky_reply(env, BETWEEN_REPLY)
        env.page.evaluate("window.__compactTransitionFrames.phase = 'second'")
        _compact(env, SECOND_NARRATION, database=database)
        _assert_settled_anchor(env, "2,1,0", BETWEEN_REPLY, between_position)
        frames: list[dict[str, Any]] = env.page.evaluate(
            "() => { const state = window.__compactTransitionFrames; state.active = false; return state.frames; }"
        )
        _assert_retained_frames(frames, first_position, between_position, before_requests)
    except Exception as error:
        try:
            _save_frame_failure(env, error)
        except Exception as diagnostic_error:
            error.add_note(f"Could not save compact transition frames: {diagnostic_error!r}")
        raise
