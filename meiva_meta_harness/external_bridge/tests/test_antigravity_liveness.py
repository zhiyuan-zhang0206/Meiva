from __future__ import annotations

import json
import sys
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgeEvents,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.state import open_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000003"),
    binding_id="c" * 32,
    generation=1,
    provider="antigravity",
    native_session_id="cascade-example",
)


class _EventSinkHost:
    def __init__(self) -> None:
        self.events: list[BridgeEvents] = []
        self.watermark = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == BRIDGE_EVENTS
        query = BridgeEvents.model_validate_json(request.content)
        self.events.append(query)
        self.watermark = query.events[-1].seq
        return httpx.Response(200, json={"watermark": self.watermark})


def _write_transcript(root: Path, cascade_id: str, rows: list[dict[str, object]]) -> Path:
    path = root / cascade_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _append_transcript(path: Path, row: dict[str, object]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(json.dumps(row) + "\n")


@contextmanager
def _spy_opens(*paths: Path) -> Generator[list[str]]:
    opened: list[str] = []
    watched = {str(path) for path in paths}

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and isinstance(args[0], str) and args[0] in watched:
            opened.append(args[0])

    sys.addaudithook(hook)
    try:
        yield opened
    finally:
        watched.clear()


def _child_summary(
    parent: str,
    *,
    status: str = "CASCADE_RUN_STATUS_IDLE",
    step_count: int = 0,
    modified: str = "2026-12-21T09:00:00Z",
    killed: bool = False,
) -> dict[str, object]:
    return {
        "status": status,
        "stepCount": step_count,
        "lastModifiedTime": modified,
        "killed": killed,
        "trajectoryMetadata": {"parentConversationId": parent, "subagentSpec": {"role": "self"}},
    }


def _five_descendant_summaries() -> dict[str, object]:
    return {
        "cascade-example": {"status": "CASCADE_RUN_STATUS_IDLE", "stepCount": 0},
        "c1-run": _child_summary(
            "cascade-example", status="CASCADE_RUN_STATUS_RUNNING", step_count=2
        ),
        "c2-run": _child_summary(
            "cascade-example", status="CASCADE_RUN_STATUS_RUNNING", step_count=3
        ),
        "c3-step": _child_summary("cascade-example", step_count=4),
        "c4-sched": _child_summary("cascade-example", step_count=3),
        "c5-holder": _child_summary("cascade-example", step_count=1),
        "gc5-bg": _child_summary("c5-holder", step_count=3),
        "c6-settled": _child_summary("cascade-example", step_count=2),
        "c-killed": _child_summary(
            "cascade-example", status="CASCADE_RUN_STATUS_RUNNING", step_count=1, killed=True
        ),
    }


def _write_transcripts(root: Path) -> tuple[Path, Path, Path]:
    c4_path = _write_transcript(
        root,
        "c4-sched",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-21T09:00:00Z",
                "tool_calls": [
                    {
                        "name": "schedule",
                        "args": {"DurationSeconds": 120, "Prompt": "check child 4"},
                    }
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-21T09:00:01Z",
                "content": "Tool is running as a background task with task id: c4-sched/task-2\n",
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-21T09:00:02Z",
                "content": "Waiting for timer.",
                "tool_calls": [],
            },
        ],
    )
    gc5_path = _write_transcript(
        root,
        "gc5-bg",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-21T09:00:00Z",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "sleep 60", "toolSummary": "Background sleep"},
                    }
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-21T09:00:01Z",
                "content": "Tool is running as a background task with task id: gc5-bg/task-2\n",
            },
        ],
    )
    c6_path = _write_transcript(
        root,
        "c6-settled",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-21T09:00:00Z",
                "content": "All done.",
                "tool_calls": [],
            }
        ],
    )
    return c4_path, gc5_path, c6_path


def _append_completions(c4_path: Path, gc5_path: Path) -> None:
    _append_transcript(
        c4_path,
        {
            "step_index": 4,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-21T09:02:00Z",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-21T09:02:00Z sender=c4-sched/task-2 "
                "priority=MESSAGE_PRIORITY_HIGH content=check child 4\n"
                "</SYSTEM_MESSAGE>"
            ),
        },
    )
    _append_transcript(
        gc5_path,
        {
            "step_index": 3,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-21T09:01:00Z",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-21T09:01:00Z sender=gc5-bg/task-2 "
                "priority=MESSAGE_PRIORITY_HIGH "
                'content=Task id "gc5-bg/task-2" finished with result:\ndone\n'
                "</SYSTEM_MESSAGE>"
            ),
        },
    )


class _FiveDescendantFakeLs:
    def __init__(self) -> None:
        self.summaries: dict[str, object] = _five_descendant_summaries()
        self.step_status: dict[str, str] = {"c3-step": "CORTEX_STEP_STATUS_RUNNING"}
        self.fail_steps: set[str] = set()
        self.step_probes: list[str] = []
        self.summaries_error = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "GetAllCascadeTrajectories":
            if self.summaries_error:
                return httpx.Response(503)
            return httpx.Response(200, json={"trajectorySummaries": self.summaries})
        if method == "GetCascadeTrajectorySteps":
            raw = object_of(json.loads, request.content)
            cid = str(raw["cascadeId"]) if is_object_dict(raw) else ""
            self.step_probes.append(cid)
            if cid in self.fail_steps:
                return httpx.Response(500)
            return httpx.Response(
                200,
                json={
                    "steps": [
                        {
                            "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                            "status": self.step_status.get(cid, "CORTEX_STEP_STATUS_DONE"),
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected RPC {method}")


def _active_ids(session: AntigravitySession) -> set[str]:
    return {sub.external_id for sub in session.last_subagents}


async def _assert_initial_liveness(
    session: AntigravitySession, tmp_path: Path, now_ts: float
) -> None:
    status, _ = await session.observe()
    assert status == "idle"
    actual = {
        sub.external_id: (
            sub.working,
            sub.has_live_schedule,
            sub.has_live_background,
            sub.active_descendants_count,
            sub.active_workers_count,
        )
        for sub in session.last_subagents
    }
    assert actual == {
        "c1-run": (True, False, False, 0, 0),
        "c2-run": (True, False, False, 0, 0),
        "c3-step": (True, False, False, 0, 0),
        "c4-sched": (False, True, False, 0, 0),
        "c5-holder": (False, False, False, 1, 1),
    }
    await _assert_sender_emits_five_items(session, tmp_path, status, now_ts)


async def _assert_sender_emits_five_items(
    session: AntigravitySession,
    tmp_path: Path,
    status: AttachedRunStatus,
    now_ts: float,
) -> None:
    host = _EventSinkHost()

    async def noop_send(_text: str, _key: str) -> None:
        return None

    async def noop_observe() -> tuple[AttachedRunStatus, frozenset[str]]:
        return status, frozenset()

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as host_http:
        bridge = BridgeClient(
            BridgeHost("https://host.example/bridge/v1", lambda: "tok", host_http), _BINDING
        )
        state = open_state(tmp_path / "state.db", _BINDING, darwin=False)
        sender = AttachedSender(
            bridge,
            state,
            AntigravityRecord(tmp_path / "record.jsonl", session_id=_BINDING.native_session_id),
            noop_send,
            noop_observe,
            active_subagents=lambda: session.last_subagents,
            clock=lambda: now_ts,
        )
        await sender.publish_projection(status)
    [emitted] = [
        ev.payload
        for batch in host.events
        for ev in batch.events
        if isinstance(ev.payload, BridgeStatus)
    ]
    assert (emitted.status, emitted.working) == ("idle", False)
    items = {
        item.item_id: (item.working, item.has_live_schedule, item.active_descendants_count)
        for item in (emitted.background_items or ())
    }
    assert items == {
        "c1-run": (True, False, 0),
        "c2-run": (True, False, 0),
        "c3-step": (True, False, 0),
        "c4-sched": (False, True, 0),
        "c5-holder": (False, False, 1),
    }


async def _assert_transient_probe_retry(
    session: AntigravitySession, fake: _FiveDescendantFakeLs
) -> None:
    c6_summary = fake.summaries["c6-settled"]
    assert isinstance(c6_summary, dict)
    fake.summaries["c6-settled"] = {**c6_summary, "lastModifiedTime": "2026-12-21T09:00:05Z"}
    fake.fail_steps.update({"c3-step", "c6-settled"})
    fake.step_probes.clear()
    assert await session.observe() == ("idle", frozenset())
    assert "c6-settled" in fake.step_probes
    assert "c3-step" in _active_ids(session)
    assert "c6-settled" not in _active_ids(session)

    fake.fail_steps.clear()
    fake.step_status["c6-settled"] = "CORTEX_STEP_STATUS_GENERATING"
    fake.step_probes.clear()
    assert await session.observe() == ("idle", frozenset())
    assert "c6-settled" in fake.step_probes
    assert "c6-settled" in _active_ids(session)


async def _assert_completion_and_unavailable_reset(
    session: AntigravitySession,
    fake: _FiveDescendantFakeLs,
    paths: tuple[Path, Path, Path],
) -> None:
    c4_path, gc5_path, c6_path = paths
    fake.step_status["c3-step"] = "CORTEX_STEP_STATUS_DONE"
    fake.step_status["c6-settled"] = "CORTEX_STEP_STATUS_DONE"
    _append_completions(c4_path, gc5_path)
    assert await session.observe() == ("idle", frozenset())
    assert _active_ids(session) == {"c1-run", "c2-run"}

    fake.summaries_error = True
    assert await session.observe() == ("unavailable", frozenset())
    assert session.last_subagents == ()
    fake.summaries_error = False
    fake.step_probes.clear()
    with _spy_opens(c4_path, gc5_path, c6_path) as opened_after_reset:
        assert await session.observe() == ("idle", frozenset())
    assert "c6-settled" in fake.step_probes
    assert str(c6_path) in opened_after_reset


async def test_session_observe_five_multidepth_descendants_cache_and_cleanup(
    tmp_path: Path,
) -> None:
    now_ts = datetime(2026, 12, 21, 9, 0, tzinfo=UTC).timestamp() + 10.0
    root = tmp_path / "brain"
    paths = _write_transcripts(root)
    server = AntigravityServer("127.0.0.1:4110", "fixture-csrf")
    fake = _FiveDescendantFakeLs()

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)) as agy_http:
        session = AntigravitySession(
            "cascade-example",
            agy_http,
            connect,
            server=server,
            record_root=root,
            clock=lambda: now_ts,
        )
        await _assert_initial_liveness(session, tmp_path, now_ts)

        # Steady state: 0 RPCs for settled children & 0 transcript opens.
        fake.step_probes.clear()
        with _spy_opens(*paths) as opened:
            assert await session.observe() == ("idle", frozenset())
        assert not ({"c6-settled", "c4-sched", "gc5-bg", "c5-holder"} & set(fake.step_probes))
        assert opened == []

        await _assert_transient_probe_retry(session, fake)
        await _assert_completion_and_unavailable_reset(session, fake, paths)


async def test_session_observe_parent_waiting_for_dependents_is_not_working() -> None:
    server = AntigravityServer("127.0.0.1:4111", "fixture-csrf")

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    "cascade-example": {
                        "status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
                        "stepCount": 0,
                    }
                }
            },
        )

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("idle", frozenset())
