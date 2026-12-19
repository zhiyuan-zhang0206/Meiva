from __future__ import annotations

import asyncio
import http.server
import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

import httpx
import psutil
import pytest

from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.antigravity.background import BackgroundState
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    discover_antigravity_server,
    read_cascade_running,
    read_descendant_snapshot,
    read_trajectory,
)
from base.lm.harness.antigravity.trajectory import AgyInterfaceError
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    IncrementalTranscriptReader,
    TranscriptSnapshot,
)
from base.lm.harness.antigravity.transport import AgyTransport, TransportClosedError
from base.lm.harness.events import ToolResult, ToolUse

FAKE_CLI = Path(__file__).with_name("fake_agy.py")


def _large_trajectory_payload(num_steps: int) -> bytes:
    steps = [
        {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {"createdAt": "2026-12-07T03:26:00Z"},
            "plannerResponse": {
                "thinking": f"step-{idx}-" + ("x" * 1800),
                "thinkingDuration": "1.2s",
                "content": f"reply-{idx}-" + ("y" * 1800),
            },
        }
        for idx in range(num_steps)
    ]
    return json.dumps(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": num_steps,
            "trajectory": {"steps": steps},
        }
    ).encode("utf-8")


def _large_summaries_payload(parent_id: str, child_id: str, noise_count: int) -> bytes:
    summaries: dict[str, object] = {
        child_id: {
            "status": "CASCADE_RUN_STATUS_RUNNING",
            "killed": False,
            "trajectoryMetadata": {"parentConversationId": parent_id},
        },
        f"{child_id}-worker-1": {
            "status": "CASCADE_RUN_STATUS_RUNNING",
            "killed": False,
            "trajectoryMetadata": {"parentConversationId": child_id},
        },
    }
    for idx in range(noise_count):
        summaries[f"hist-{idx:04d}"] = {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "killed": False,
            "summary": "historical conversation " + ("z" * 4000),
            "trajectoryMetadata": {"parentConversationId": f"other-{idx:04d}"},
        }
    return json.dumps({"trajectorySummaries": summaries}).encode("utf-8")


def _write_transcript_rows(path: Path, count: int) -> None:
    lines = [
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "step_index": idx,
                "content": f"msg-{idx}-" + ("a" * 1000),
            }
        )
        + "\n"
        for idx in range(count)
    ]
    _ = path.write_text("".join(lines), encoding="utf-8")


async def test_read_trajectory_and_descendant_snapshot_decode_off_the_event_loop() -> None:
    # The invariant is where the decode runs, so the test observes the thread of every decode
    # call (a profile hook, not a stall timer): a lag bound on a shared CI runner measures the
    # runner, and the decode itself holds the GIL for tens of milliseconds even when offloaded.
    traj_bytes = _large_trajectory_payload(200)
    summaries_bytes = _large_summaries_payload("parent-conv", "child-conv", 20)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = (
                summaries_bytes if self.path.endswith("/GetAllCascadeTrajectories") else traj_bytes
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    token = f"tok-{port}"
    server = AntigravityServer(address=f"127.0.0.1:{port}", csrf_token=token)

    decode_threads: list[int] = []

    def record_decode_thread(frame: FrameType, event: str, arg: object) -> None:
        del arg
        code = frame.f_code
        if (
            event == "call"
            and code.co_name == "_rpc_object"
            and Path(code.co_filename).name == "rpc.py"
        ):
            decode_threads.append(threading.get_ident())

    loop_thread = threading.get_ident()
    threading.setprofile_all_threads(record_decode_thread)
    try:
        traj = await read_trajectory(server, "parent-conv", timeout=10.0)
        snap = await read_descendant_snapshot(server, "parent-conv", timeout=10.0)
    finally:
        threading.setprofile_all_threads(None)
        httpd.shutdown()
        httpd.server_close()

    assert traj.num_steps == 200
    assert len(traj.steps) == 200
    assert snap.active_descendants == {"child-conv": 1}
    assert snap.active_direct == frozenset({"child-conv"})
    assert len(decode_threads) == 2, "expected one decode per read; was the decoder renamed?"
    assert loop_thread not in decode_threads, "a read decoded its JSON on the event-loop thread"


def test_incremental_transcript_reader_caches_unchanged_and_appends_tail(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    _write_transcript_rows(path, 3000)

    reader = IncrementalTranscriptReader()
    initial = reader.read(path)
    full = TranscriptSnapshot.read(path)
    assert initial.rows == full.rows
    assert initial.offsets == full.offsets
    assert initial.file_id == full.file_id

    t0 = time.perf_counter()
    for _ in range(20):
        assert len(reader.read(path).rows) == 3000
    cached_avg_ms = (time.perf_counter() - t0) * 1000.0 / 20
    assert cached_avg_ms < 5.0, f"expected O(1) cache hit, got {cached_avg_ms:.2f}ms/read"

    ledger = inputs_path(path)
    record_sent_input(
        ledger,
        key="input-key-1",
        min_offset=path.stat().st_size,
        text_sha256=text_sha256("hello incremental"),
        image_count=0,
    )
    appended = (
        json.dumps(
            {
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nhello incremental\n</USER_REQUEST>",
            }
        )
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "step_index": 3000, "content": "world"})
        + "\n"
    )
    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(appended)

    inc = reader.read(path)
    full_after = TranscriptSnapshot.read(path)
    assert inc.rows == full_after.rows
    assert inc.offsets == full_after.offsets
    assert inc.fresh == full_after.fresh
    assert inc.fresh is not None
    record_bound_inputs(*inc.fresh)

    after_bind = reader.read(path)
    assert after_bind.rows == TranscriptSnapshot.read(path).rows
    assert after_bind.fresh is None


def test_incremental_transcript_reader_handles_partial_line_and_truncation(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    _write_transcript_rows(path, 3)

    reader = IncrementalTranscriptReader()
    assert len(reader.read(path).rows) == 3

    partial = json.dumps({"type": "PLANNER_RESPONSE", "step_index": 3, "content": "split-line"})
    mid = len(partial) // 2
    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(partial[:mid])

    before_newline = reader.read(path)
    assert before_newline.rows == TranscriptSnapshot.read(path).rows
    assert len(before_newline.rows) == 3

    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(partial[mid:] + "\n")

    completed = reader.read(path)
    full_completed = TranscriptSnapshot.read(path)
    assert completed.rows == full_completed.rows
    assert completed.offsets == full_completed.offsets
    assert len(completed.rows) == 4

    _ = path.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": "reset"}) + "\n")
    rewritten = reader.read(path)
    full_rewritten = TranscriptSnapshot.read(path)
    assert rewritten.rows == full_rewritten.rows
    assert rewritten.offsets == full_rewritten.offsets


async def test_descendant_refresh_backs_off_when_unchanged_and_resets_on_activity() -> None:
    timers = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC", False), timers=timers, now=timers.now)
    fetches: list[bool] = []
    tasks: list[asyncio.Task[None]] = []

    async def fake_fetch(force_fresh: bool) -> tuple[dict[str, int], frozenset[str]]:
        fetches.append(force_fresh)
        return {"child-a": 0}, frozenset({"child-a"})

    tracker = BackgroundTracker(
        BackgroundState.configured(subagent_silence_seconds=7200.0),
        clock=clock,
        invalidate_wait=lambda: None,
        child_label=lambda _cid: None,
        spawn=lambda coro: (t := asyncio.create_task(coro), tasks.append(t), t)[2],
        fetch_descendants=fake_fetch,
        descendant_refresh_interval=5.0,
    )

    tracker.observe_tool(ToolUse("t1", "call-1", "invoke_subagent", {"Role": "Worker"}))
    tracker.observe_tool(
        ToolResult(
            "t1",
            "call-1",
            is_error=False,
            content='Created the following subagent: {"conversationId": "child-a", "role": "Worker"}',
        )
    )
    _ = await asyncio.gather(*tasks)
    tasks.clear()
    assert len(fetches) == 1

    for _ in range(180):
        timers.advance(1.0)
        _ = tracker.tick(foreground_active=False)
        if tasks:
            _ = await asyncio.gather(*tasks)
            tasks.clear()

    assert len(fetches) <= 9

    tracker.observe_tool(
        ToolUse("t2", "call-2", "send_message", {"Recipient": "child-a", "Message": "ping"})
    )
    tracker.observe_tool(
        ToolResult("t2", "call-2", is_error=False, content='Message sent to "child-a".')
    )
    if tasks:
        _ = await asyncio.gather(*tasks)
        tasks.clear()
    before = len(fetches)
    timers.advance(5.0)
    _ = tracker.tick(foreground_active=False)
    if tasks:
        _ = await asyncio.gather(*tasks)
        tasks.clear()
    assert len(fetches) == before + 1


async def test_transport_descendant_snapshot_cancel_and_close_safety(tmp_path: Path) -> None:
    first_entered = threading.Event()
    release_first = threading.Event()
    calls = 0
    payload = _large_summaries_payload("conv-parent", "child-1", 2)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal calls
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            calls += 1
            if calls == 1:
                first_entered.set()
                _ = release_first.wait(timeout=5.0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            _ = self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    token = f"tok-{port}"
    server = AntigravityServer(address=f"127.0.0.1:{port}", csrf_token=token)

    timers = ManualTimers()
    transport = AgyTransport(
        AntigravityConfig(
            cwd=tmp_path,
            executable=(sys.executable, str(FAKE_CLI)),
            descendant_rpc_timeout_seconds=5.0,
        ),
        environ={"HOME": str(tmp_path)},
        owner_uid=1000,
        generation_id="gen-cancel-test",
        clock=timers,
    )
    await transport.start()
    transport._rpc_server = server
    try:
        caller_a = asyncio.create_task(
            transport.descendant_snapshot(conversation_id="conv-parent", max_age=5.0)
        )
        assert await asyncio.to_thread(first_entered.wait, 5.0)
        caller_b = asyncio.create_task(
            transport.descendant_snapshot(conversation_id="conv-parent", max_age=5.0)
        )
        await asyncio.sleep(0)
        _ = caller_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await caller_a
        release_first.set()
        snap = await caller_b
        assert snap.active_descendants == {"child-1": 1}
        assert calls == 2
        await transport.close()
        assert transport._rpc_client is None
        with pytest.raises(TransportClosedError):
            _ = transport._http_client()
    finally:
        release_first.set()
        await transport.close()
        httpd.shutdown()
        httpd.server_close()


def test_discover_antigravity_server_hub_json_ordering_and_validation(tmp_path: Path) -> None:
    daemon_dir = tmp_path / "daemon"
    daemon_dir.mkdir()
    live_token = f"live-{tmp_path.name}"
    _ = (daemon_dir / "hub_100.json").write_text("{not-json", encoding="utf-8")
    _ = (daemon_dir / "hub_110.json").write_text("[1, 2, 3]", encoding="utf-8")
    _ = (daemon_dir / "hub_120.json").write_text(
        json.dumps({"httpPort": 12000, "csrfToken": "   "}), encoding="utf-8"
    )
    _ = (daemon_dir / "hub_130.json").write_text(
        json.dumps({"httpPort": True, "csrfToken": "bool-port"}), encoding="utf-8"
    )
    _ = (daemon_dir / "hub_140.json").write_text(
        json.dumps({"pid": 99999, "httpPort": 14000, "csrfToken": "dead-pid"}), encoding="utf-8"
    )
    _ = (daemon_dir / "hub_150.json").write_text(
        json.dumps({"pid": True, "httpPort": 15000, "csrfToken": "bool-pid"}), encoding="utf-8"
    )
    _ = (daemon_dir / "hub_160.json").write_text(
        json.dumps({"pid": 4242, "httpPort": 16000, "csrfToken": "unresponsive"}), encoding="utf-8"
    )
    _ = (daemon_dir / "hub_170.json").write_text(
        json.dumps({"httpPort": 17000, "csrfToken": live_token}), encoding="utf-8"
    )
    _ = (daemon_dir / "hub_180.json").write_text(
        json.dumps({"pid": 4242, "httpPort": 18000, "csrfToken": "later-server"}), encoding="utf-8"
    )

    checked_pids: list[int] = []
    probed: list[tuple[AntigravityServer, float]] = []

    def fake_pid_exists(pid: int) -> bool:
        checked_pids.append(pid)
        return pid == 4242

    def fake_probe(candidate: AntigravityServer, timeout: float) -> bool:
        probed.append((candidate, timeout))
        return candidate.csrf_token == live_token

    def unexpected_process_iter(_attrs: list[str]) -> list[psutil.Process]:
        raise AssertionError("process_iter fallback should not run when hub_*.json succeeds")

    found = discover_antigravity_server(
        timeout=2.0,
        daemon_dir=daemon_dir,
        pid_exists=fake_pid_exists,
        probe=fake_probe,
        process_iter=unexpected_process_iter,
    )
    assert found == AntigravityServer(address="127.0.0.1:17000", csrf_token=live_token)
    assert checked_pids == [99999, 4242]
    assert [srv.address for srv, _ in probed] == ["127.0.0.1:16000", "127.0.0.1:17000"]


def test_discover_antigravity_server_real_http_hub_json_via_home_dir(tmp_path: Path) -> None:
    seen_tokens: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            seen_tokens.append(self.headers.get("x-codeium-csrf-token"))
            body = json.dumps({"workspaceInfos": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    token = f"real-hub-{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        daemon_dir = tmp_path / ".gemini" / "antigravity" / "daemon"
        daemon_dir.mkdir(parents=True)
        _ = (daemon_dir / f"hub_{port}.json").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "httpPort": port,
                    "httpsPort": port + 1,
                    "lsVersion": "2.41.1",
                    "csrfToken": token,
                }
            ),
            encoding="utf-8",
        )
        found = discover_antigravity_server(home_dir=tmp_path)
        assert found == AntigravityServer(address=f"127.0.0.1:{port}", csrf_token=token)
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen_tokens == [token]


@dataclass(frozen=True)
class _FakeAddr:
    port: int


@dataclass(frozen=True)
class _FakeConn:
    status: str
    laddr: _FakeAddr | None


@dataclass(frozen=True)
class _FakeProc:
    info: dict[str, object]
    conns: list[_FakeConn]

    def net_connections(self, kind: str = "inet") -> list[_FakeConn]:
        del kind
        return self.conns


def test_discover_antigravity_server_falls_back_to_process_iter_and_errors(tmp_path: Path) -> None:
    missing_daemon_dir = tmp_path / "missing-daemon"
    proc_token = f"proc-{tmp_path.name}"
    fake_proc = _FakeProc(
        info={
            "pid": 777,
            "name": "language_server_macos_arm",
            "cmdline": ["/Applications/Antigravity/language_server", f"--csrf_token={proc_token}"],
        },
        conns=[_FakeConn(status=psutil.CONN_LISTEN, laddr=_FakeAddr(port=41234))],
    )

    found = discover_antigravity_server(
        daemon_dir=missing_daemon_dir,
        probe=lambda candidate, _timeout: candidate.csrf_token == proc_token,
        process_iter=lambda _attrs: [fake_proc],
    )
    assert found == AntigravityServer(address="127.0.0.1:41234", csrf_token=proc_token)

    with pytest.raises(RuntimeError, match="No running Antigravity language_server"):
        _ = discover_antigravity_server(
            daemon_dir=missing_daemon_dir,
            probe=lambda _candidate, _timeout: False,
            process_iter=lambda _attrs: [],
        )


async def test_trajectory_response_budget_is_opt_in() -> None:
    payload = _large_trajectory_payload(2)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/GetCascadeTrajectory")
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        server = AntigravityServer("app:1234", "fixture-token")
        uncapped = await read_trajectory(server, "parent-conv", client=client)
        capped = await read_trajectory(server, "parent-conv", client=client, max_bytes=len(payload))
        assert capped == uncapped
        with pytest.raises(AgyInterfaceError, match="response limit"):
            _ = await read_trajectory(
                server, "parent-conv", client=client, max_bytes=len(payload) - 1
            )


@pytest.mark.parametrize(
    ("run_status", "unfinished", "step_status", "running"),
    [
        ("IDLE", False, "DONE", False),
        ("RUNNING", True, "DONE", True),
        ("WAITING_FOR_DEPENDENTS", True, "DONE", True),
        ("IDLE", True, "RUNNING", True),
        ("IDLE", True, "GENERATING", True),
        ("IDLE", True, "WAITING", False),
    ],
)
async def test_long_cascade_status_uses_summary_and_only_needs_steps_when_idle_and_unfinished(
    run_status: str, unfinished: bool, step_status: str, running: bool
) -> None:
    count = 6300
    legacy = _large_trajectory_payload(count)
    assert len(legacy) > 24_000_000
    summary = {
        "status": f"CASCADE_RUN_STATUS_{run_status}",
        "stepCount": count,
        **({"notFullyIdle": True} if unfinished else {}),
    }
    summary_wire = json.dumps({"trajectorySummaries": {"target-cascade": summary}}).encode()
    steps = [{"status": "CORTEX_STEP_STATUS_DONE"} for _ in range(count)]
    steps[1]["status"] = f"CORTEX_STEP_STATUS_{step_status}"
    steps_wire = json.dumps({"steps": steps}).encode()
    responses: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetAllCascadeTrajectories"):
            responses.append(len(summary_wire))
            return httpx.Response(200, content=summary_wire)
        assert request.url.path.endswith("/GetCascadeTrajectorySteps")
        assert json.loads(request.content) == {
            "cascadeId": "target-cascade",
            "trajectoryVerbosity": "CLIENT_TRAJECTORY_VERBOSITY_PROD_UI",
            "disableRehydration": True,
        }
        responses.append(len(steps_wire))
        return httpx.Response(200, content=steps_wire)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        server = AntigravityServer("app:1234", "fixture-token")
        assert await read_cascade_running(server, "target-cascade", client=client) is running
    if run_status == "IDLE" and unfinished:
        assert responses == [len(summary_wire), len(steps_wire)]
        assert sum(responses) < len(legacy) // 70
    else:
        assert responses == [len(summary_wire)]
        assert sum(responses) < 170
