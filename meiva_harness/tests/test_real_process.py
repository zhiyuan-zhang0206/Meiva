"""Real `meiva_harness.cli session` subprocess tests: protocol errors, stop receipts, and host death."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import uuid4

import psutil
import pytest

from base.api_contracts.harness import ForkThreadRequest
from base.api_contracts.harness.arp.commands import HarnessInput, SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ArpEvent,
    CompactionFailed,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputReceived,
    InputRejected,
    ModelCallFinished,
    ReasoningDelta,
    SessionFailed,
    SessionStarted,
    StreamEndReason,
    TextBlockCompleted,
    TextDelta,
    TimelineItemAdded,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.api_contracts.harness.arp.jsonl import (
    ArpCommand,
    CallUsage,
    CompactFrame,
    InterruptFrame,
    MeivaPrompt,
    RecordRequest,
    dump_command,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.host.capabilities.host_capability_wire import (
    MemoryHit,
    MemorySearchRead,
    SearchMemory,
)
from base.clock import SYSTEM_TIMERS, Deadline
from base.daemon.tests.host_sdk_stub import host_sdk_stub
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_METADATA,
    CheckpointSeal,
)
from base.paths import chrome_mcp_socket, computer_mcp_socket, run_dir
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    read_meiva_harness_checkpoint,
)
from meiva_harness.record_wire import call_journal_path, database_path, fork_thread, read_records
from meiva_harness.storage.schema import CALL_JOURNAL_DB, MEIVA_HARNESS_DB
from meiva_harness.tests.consumed_inputs import consumed_input_keys
from meiva_harness.tests.spec_fixture import THREAD, make_launch_spec

_FAST = "meiva_harness.tests.fake_model:make_model"
_SLOW = "meiva_harness.tests.fake_model:make_slow_model"
# How long a test waits for a real process before it counts as stuck.
_WAIT_S = 60.0


def _input_frame(key: str, *, inbox_id: int = 1) -> HarnessInput:
    return HarnessInput(
        key,
        (),
        prompt=MeivaPrompt(
            inbox_id=inbox_id,
            text="hello harness",
            source="user",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            claimed_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )


def _started(spec: HarnessLaunchSpec) -> SessionStarted:
    return SessionStarted(
        str(THREAD), spec.model, str(spec.workspace), resumed=False, standing_context=False
    )


def _real_spec(
    root: Path,
    *,
    llm_override: str = _FAST,
    credentials: dict[str, str] | None = None,
    host_sdk_socket: Path | None = None,
    settings: dict[str, object] | None = None,
) -> HarnessLaunchSpec:
    spec = make_launch_spec(
        root,
        llm_override=llm_override,
        credentials=credentials,
        host_sdk_socket=host_sdk_socket,
    )
    if settings is not None:
        spec = spec.model_copy(update={"settings": {**spec.settings, **settings}})
    return spec


async def _spawn_real(
    spec: HarnessLaunchSpec, spec_path: Path, *, stdout: int = asyncio.subprocess.PIPE
) -> asyncio.subprocess.Process:
    _ = spec_path.write_bytes(dump_launch_spec(spec))
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_harness.cli",
        "session",
        "--spec",
        str(spec_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=stdout,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(spec.workspace),
        env=dict(spec.environment),
    )


async def _read_real_frame(
    process: asyncio.subprocess.Process, *, all_events: bool = False
) -> ArpEvent:
    assert process.stdout is not None
    while True:
        line = await asyncio.wait_for(process.stdout.readline(), _WAIT_S)
        assert line, await _stderr(process)
        frame = parse_event(line)
        if all_events or not isinstance(
            frame,
            (
                SessionStarted,
                TurnStarted,
                InputInContext,
                TextBlockCompleted,
                TextDelta,
                ReasoningDelta,
                ContextUsage,
                ModelCallFinished,
                TimelineItemAdded,
            ),
        ):
            return frame


async def _stderr(process: asyncio.subprocess.Process) -> str:
    if process.stderr is None:
        return ""
    return (await process.stderr.read()).decode("utf-8", errors="replace")


async def _wait_real_exit(process: asyncio.subprocess.Process) -> int:
    if process.stdin is not None:
        process.stdin.close()
    try:
        return await asyncio.wait_for(process.wait(), _WAIT_S)
    finally:
        if process.returncode is None:
            process.kill()
            _ = await process.wait()


async def _stop_real(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.kill()
        _ = await process.wait()


async def _write_frame(process: asyncio.subprocess.Process, frame: ArpCommand) -> None:
    assert process.stdin is not None
    process.stdin.write(dump_command(frame))
    await process.stdin.drain()


def _seal(spec: HarnessLaunchSpec) -> CheckpointSeal:
    with MEIVA_HARNESS_DB.read(database_path(spec.meiva_home, spec.agent), timeout_s=2) as conn:
        checkpoint = read_meiva_harness_checkpoint(conn, thread_id=str(THREAD))
    assert checkpoint is not None
    raw = checkpoint.metadata.get(MEIVA_HARNESS_CHECKPOINT_METADATA)
    return CheckpointSeal.model_validate(raw)


async def test_real_process_rejects_unknown_frame_after_accept(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "after"
    spec = _real_spec(root, llm_override=_SLOW)
    process = await _spawn_real(spec, tmp_path.resolve() / "after.json")
    try:
        await _write_frame(process, _input_frame("a" * 64))
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived)
        assert process.stdin is not None
        process.stdin.write(b'{"version":3,"command":{"type":"unknown"}}\n')
        await process.stdin.drain()
        failure = await _read_real_frame(process)
        assert isinstance(failure, SessionFailed)
        assert failure.stream_end is not None
        assert failure.stream_end.reason is StreamEndReason.PROTOCOL_ERROR
        assert await _wait_real_exit(process) != 0
    finally:
        await _stop_real(process)


async def test_real_process_stdin_eof_mid_turn_writes_a_clean_interrupted_checkpoint(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve() / "eof"
    spec = _real_spec(root, llm_override=_SLOW)
    key = "b" * 64
    process = await _spawn_real(spec, tmp_path.resolve() / "eof.json")
    try:
        await _write_frame(process, _input_frame(key))
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived)
        assert process.stdin is not None
        process.stdin.close()
        await process.stdin.wait_closed()
        frame = await _read_real_frame(process)
        assert isinstance(frame, TurnCompleted)
        assert frame.committed is not None
        assert frame.committed.status == "interrupted"
        assert await _wait_real_exit(process) == 0
        seal = _seal(spec)
        assert seal.final
        assert [
            receipt.request.kind for receipt in seal.stop_receipts if receipt.state == "stopped"
        ] == ["interrupt"]
        with MEIVA_HARNESS_DB.read(database_path(spec.meiva_home, spec.agent), timeout_s=2) as conn:
            assert consumed_input_keys(conn, (key,)) == frozenset({key})
        assert frame.committed.reply is None
        request = RecordRequest(
            version=3,
            type="read_records",
            agent=spec.agent,
            thread_id=spec.thread_id,
            meiva_home=spec.meiva_home,
            input_keys=(key,),
            turn_refs=(),
        )
        assert read_records(request).turns == (frame.committed,)
    finally:
        await _stop_real(process)


def _records(spec: HarnessLaunchSpec, *keys: str, after_seq: int | None = None) -> RecordRequest:
    return RecordRequest(
        version=3,
        type="read_records",
        agent=spec.agent,
        thread_id=spec.thread_id,
        meiva_home=spec.meiva_home,
        input_keys=keys,
        turn_refs=(),
        after_seq=after_seq,
    )


async def test_real_pipe_backpressure_keeps_stdin_interrupt_and_timer_live(tmp_path: Path) -> None:
    gate = tmp_path / "timer-ran"
    spec = _real_spec(
        tmp_path / "pressure",
        llm_override="meiva_harness.tests.fake_model:make_backpressured_model",
    )
    spec = spec.model_copy(
        update={"environment": {**spec.environment, "MEIVA_HARNESS_TEST_GATE": str(gate)}}
    )
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as stdout, os.fdopen(write_fd, "wb") as child_stdout:
        process = await _spawn_real(spec, tmp_path / "pressure.json", stdout=child_stdout.fileno())
        child_stdout.close()
        key = "p" * 64
        request = _records(spec, key)
        try:
            # The Host deliberately never drains the pipe until the interrupt is durable.
            await _write_frame(process, _input_frame(key))
            async with asyncio.timeout(10):
                while not gate.exists():
                    await asyncio.sleep(0.02)
                await _write_frame(process, InterruptFrame(turn_id=key))
                while not (turns := (await asyncio.to_thread(read_records, request)).turns):
                    await asyncio.sleep(0.02)
            assert [turn.status for turn in turns] == ["interrupted"]
            assert process.returncode is None
            draining = asyncio.create_task(asyncio.to_thread(stdout.read))
            assert await _wait_real_exit(process) == 0
            events = [parse_event(line) for line in (await draining).splitlines()]
            assert events[1:4] == [
                InputReceived(key, AckSignal.STRONG, 1),
                TurnStarted(key, TurnOrigin.INPUT, (key,), 1),
                InputInContext(key, key, 1),
            ]
            assert any(
                isinstance(event, TextDelta) and len(event.text) == 524_288 for event in events
            )
            assert [event.committed for event in events if isinstance(event, TurnCompleted)] == [
                turns[0]
            ]
        finally:
            await _stop_real(process)


async def test_zero_input_compact_on_a_fork_is_found_by_the_offline_call_cursor(
    tmp_path: Path,
) -> None:
    spec = _real_spec(tmp_path / "source")
    source = await _spawn_real(spec, tmp_path / "source.json")
    try:
        _ = await _run_real_turn(source, "s" * 64, inbox_id=1)
        assert await _wait_real_exit(source) == 0
    finally:
        await _stop_real(source)

    agent = uuid4()
    target = spec.model_copy(update={"agent": agent, "thread_id": str(agent)})
    _ = fork_thread(
        ForkThreadRequest(
            version=3,
            type="fork_thread",
            source_agent=spec.agent,
            source_thread_id=spec.thread_id,
            target_agent=target.agent,
            target_thread_id=target.thread_id,
            meiva_home=spec.meiva_home,
            darwin=spec.darwin,
        )
    )
    fork = await _spawn_real(target, tmp_path / "fork.json")
    try:
        await _write_frame(
            fork,
            CompactFrame(
                command_id=1, claimed_at=datetime(2026, 1, 1, tzinfo=UTC), open_questions=()
            ),
        )
        [call] = await _read_compaction_calls(fork)
        assert call.inbox_id is None
        assert await _wait_real_exit(fork) == 0
    finally:
        await _stop_real(fork)

    with CALL_JOURNAL_DB.read(call_journal_path(target.meiva_home, agent), timeout_s=1) as conn:
        assert conn.execute("SELECT input_key FROM model_calls").fetchall() == [(None,)]
    offline = read_records(_records(target, after_seq=0))
    assert offline.calls == (call,)
    assert offline.turns == () and offline.next_seq is None and offline.unreadable_calls is None


async def _read_compaction_calls(process: asyncio.subprocess.Process) -> list[CallUsage]:
    calls: list[CallUsage] = []
    while True:
        frame = await _read_real_frame(process, all_events=True)
        match frame:
            case ModelCallFinished(call=call):
                calls.append(call)
            case ContextCompacted(command_id=1):
                return calls
            case SessionFailed() | CompactionFailed():
                raise AssertionError(frame)
            case _:
                pass


@pytest.mark.parametrize("mode", ["auto_compacted", "self_compacting"])
async def test_real_compaction_replays_pre_reset_work_from_sqlite(
    tmp_path: Path, mode: str
) -> None:
    spec = _real_spec(
        tmp_path / "replay", llm_override=f"meiva_harness.tests.fake_model:make_{mode}_model"
    )
    process = await _spawn_real(spec, tmp_path / "replay.json")
    key = "c" * 64
    try:
        _ = await _run_real_turn(process, "h" * 64, inbox_id=1)
        await _assert_real_turn_started(process, key, inbox_id=2)
        assert isinstance(await _read_real_frame(process), ContextCompacted)
        assert isinstance(await _read_real_frame(process), TurnCompleted)
        assert await _wait_real_exit(process) == 0
    finally:
        await _stop_real(process)

    # Reconstruct from the record alone. The live frames (including its terminal) were discarded.
    [turn] = read_records(_records(spec, key)).turns
    assert turn.reply is not None and "summary=True" in turn.reply
    timeline = [(item.kind, item.payload) for item in turn.items]
    milestones = [
        ("reasoning", "A completed thought before compaction"),
        ("assistant_message", "A completed step before compaction"),
        ("tool_call", "print('worked')"),
        ("tool_call_output", "worked"),
        ("assistant_message", turn.reply),
    ]
    positions: list[int] = []
    for wanted, text in milestones:
        matched = [
            i for i, (kind, payload) in enumerate(timeline) if kind == wanted and text in payload
        ]
        assert matched, (wanted, text, timeline)
        positions.append(matched[0])
    assert positions == sorted(positions)
    assert all("a reply from before the compaction" not in payload for _, payload in timeline)
    assert len({item.item_id for item in turn.items}) == len(turn.items)


async def test_real_process_self_stops_on_a_stall_with_a_stall_receipt(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "stall"
    spec = _real_spec(
        root,
        llm_override=_SLOW,
        settings={"host_turn_no_progress_timeout_seconds": 0.1},
    )
    process = await _spawn_real(spec, tmp_path.resolve() / "stall.json")
    try:
        await _write_frame(process, _input_frame("c" * 64))
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived)
        frame = await _read_real_frame(process)
        assert isinstance(frame, TurnCompleted)
        assert frame.committed is not None
        assert frame.committed.status == "interrupted"
        assert await _wait_real_exit(process) == 0
        seal = _seal(spec)
        assert seal.final
        assert [
            receipt.request.kind for receipt in seal.stop_receipts if receipt.state == "stopped"
        ] == ["stall"]
    finally:
        await _stop_real(process)


async def test_real_harness_reads_its_credentials_file_only_when_a_turn_arrives(
    tmp_path: Path,
) -> None:
    spec = _real_spec(tmp_path.resolve() / "lazy-credentials")
    assert spec.credentials_file is not None
    spec.credentials_file.unlink()
    spec_path = tmp_path / "launch.json"
    idle = await _spawn_real(spec, spec_path)
    try:
        assert idle.stdin is not None and idle.stdout is not None
        idle.stdin.close()
        assert parse_event(await asyncio.wait_for(idle.stdout.read(), _WAIT_S)) == _started(spec)
        assert await _wait_real_exit(idle) == 0
    finally:
        await _stop_real(idle)

    active = await _spawn_real(spec, spec_path)
    try:
        await _write_frame(active, _input_frame("d" * 64))
        error = await _read_real_frame(active)
        assert isinstance(error, SessionFailed)
        assert error.stream_end is not None
        assert error.stream_end.reason is StreamEndReason.CONFIGURATION_ERROR
        assert error.error == "Meiva Harness could not read host credentials"
    finally:
        await _stop_real(active)


async def test_real_process_discovers_host_sdk_and_direct_desktop_mcp_sockets(
    tmp_path: Path,
) -> None:
    seen: list[SearchMemory] = []

    def answer(request: object) -> MemorySearchRead:
        assert isinstance(request, SearchMemory)
        seen.append(request)
        return MemorySearchRead(
            hits=(
                MemoryHit(
                    path="note.md",
                    description="recall fixture",
                    tags=(),
                    score=0.9,
                    chunk="remember fixture",
                ),
            )
        )

    with host_sdk_stub(answer) as stub:
        spec = _real_spec(
            stub.path.parent / "sdk",
            llm_override="meiva_harness.tests.fake_model:make_sdk_probe_model",
            host_sdk_socket=stub.path,
        )
        run_dir(spec.meiva_home).mkdir(parents=True, exist_ok=True)
        chrome_mcp_socket(spec.meiva_home, 9222).touch()
        computer_mcp_socket(spec.meiva_home).touch()
        process = await _spawn_real(spec, tmp_path.resolve() / "sdk.json")
        try:
            await _write_frame(process, _input_frame("d" * 64))
            assert isinstance(await _read_real_frame(process), InputReceived)
            result = await _read_real_frame(process)
            assert isinstance(result, TurnCompleted), result
            assert result.committed is not None
            assert result.committed.status == "completed"
            assert await _wait_real_exit(process) == 0
        finally:
            await _stop_real(process)
    assert [request.purpose for request in seen] == ["recall"]
    assert seen[0].query == "sdk probe"


async def _assert_consumed_within(
    spec: HarnessLaunchSpec, keys: tuple[str, ...], *, attempts: int, message: str
) -> None:
    expected = frozenset(keys)
    database = database_path(spec.meiva_home, spec.agent)
    last_error: Exception | None = None
    for _ in range(attempts):
        if database.is_file():
            try:
                with MEIVA_HARNESS_DB.read(database, timeout_s=2) as conn:
                    if consumed_input_keys(conn, keys) == expected:
                        return
            except (OSError, SQLiteError, ValueError) as exc:
                last_error = exc
        await asyncio.sleep(0.02)
    raise AssertionError(message) from last_error


async def test_real_process_consumed_inputs_are_written_before_the_final_checkpoint(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve() / "mid"
    spec = _real_spec(root, llm_override=_SLOW)
    key = "e" * 64
    process = await _spawn_real(spec, tmp_path.resolve() / "mid.json")
    try:
        await _write_frame(process, _input_frame(key))
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived)
        await _assert_consumed_within(
            spec,
            (key,),
            attempts=200,
            message="the non-final claim seal did not record consumed_inputs",
        )
        assert process.returncode is None
        assert process.stdin is not None
        process.stdin.close()
        await process.stdin.wait_closed()
        frame = await _read_real_frame(process)
        assert isinstance(frame, TurnCompleted)
        assert frame.committed is not None
        assert frame.committed.status == "interrupted"
        assert await _wait_real_exit(process) == 0
    finally:
        await _stop_real(process)


async def test_real_process_records_consumed_inputs_for_a_steered_mid_turn_checkpoint(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve() / "steered"
    gate = root / "step-gate"
    spec = _real_spec(
        root,
        llm_override="meiva_harness.tests.fake_model:make_two_step_gated_model",
    )
    spec = spec.model_copy(
        update={
            "environment": {
                **spec.environment,
                "MEIVA_HARNESS_TEST_GATE": str(gate),
            }
        }
    )
    first, second = "f" * 64, "a" * 64
    process = await _spawn_real(spec, tmp_path.resolve() / "steered.json")
    try:
        await _write_frame(process, _input_frame(first, inbox_id=1))
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived)
        await _assert_consumed_within(
            spec,
            (first,),
            attempts=200,
            message="the first input was not recorded as consumed",
        )
        await _write_frame(
            process,
            SteerCommand(generation=1, turn_id=first, input=_input_frame(second, inbox_id=2)),
        )
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived) and accepted.key == second
        Path(f"{gate}.0").touch()
        await _assert_consumed_within(
            spec,
            (first, second),
            attempts=300,
            message="the steered input was not recorded before the final checkpoint",
        )
        assert process.returncode is None
        process.kill()
        _ = await process.wait()
        assert not Path(f"{gate}.1").exists()
    finally:
        await _stop_real(process)


async def _assert_real_turn_started(
    process: asyncio.subprocess.Process, key: str, *, inbox_id: int
) -> None:
    await _write_frame(process, _input_frame(key, inbox_id=inbox_id))
    assert await _read_real_frame(process) == InputReceived(key, AckSignal.STRONG, 1)
    assert await _read_real_frame(process, all_events=True) == TurnStarted(
        key, TurnOrigin.INPUT, (key,), 1
    )
    assert await _read_real_frame(process, all_events=True) == InputInContext(key, key, 1)


async def _run_real_turn(
    process: asyncio.subprocess.Process, key: str, *, inbox_id: int
) -> TurnCompleted:
    await _assert_real_turn_started(process, key, inbox_id=inbox_id)
    result = await _read_real_frame(process)
    assert isinstance(result, TurnCompleted)
    assert result.committed is not None
    assert (result.turn_id, result.committed.status, result.committed.input_keys) == (
        key,
        "completed",
        (key,),
    )
    assert process.returncode is None
    return result


async def test_real_session_keeps_one_child_across_turns_and_compact(tmp_path: Path) -> None:
    spec = _real_spec(tmp_path.resolve() / "resident")
    process = await _spawn_real(spec, tmp_path.resolve() / "resident.json")
    first, second, stale = "1" * 64, "2" * 64, "3" * 64
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    try:
        assert await _read_real_frame(process, all_events=True) == _started(spec)
        result = await _run_real_turn(process, first, inbox_id=1)

        await _write_frame(process, InterruptFrame(turn_id=first))
        await _write_frame(
            process,
            SteerCommand(generation=1, turn_id=first, input=_input_frame(stale, inbox_id=3)),
        )
        assert isinstance(await _read_real_frame(process), InputRejected)
        await _write_frame(process, CompactFrame(command_id=1, claimed_at=started_at))
        compacted = await _read_real_frame(process)
        assert isinstance(compacted, ContextCompacted) and compacted.command_id == 1
        assert process.returncode is None

        later = await _run_real_turn(process, second, inbox_id=2)
        assert later.committed is not None and result.committed is not None
        assert later.committed.ref.checkpoint_id != result.committed.ref.checkpoint_id
        assert await _wait_real_exit(process) == 0
        with MEIVA_HARNESS_DB.read(database_path(spec.meiva_home, spec.agent), timeout_s=2) as conn:
            assert consumed_input_keys(conn, (first, second, stale)) == {first, second}
    finally:
        await _stop_real(process)


async def _host_child_identity(host: asyncio.subprocess.Process) -> psutil.Process:
    assert host.stdout is not None
    line = await asyncio.wait_for(host.stdout.readline(), _WAIT_S)
    if line.startswith(b"{"):
        event = parse_event(line)
        assert isinstance(event, SessionStarted) and event.session_id == str(THREAD)
        line = await asyncio.wait_for(host.stdout.readline(), _WAIT_S)
    pid, group, host_group = map(int, line.split())
    assert group == host_group == host.pid
    return psutil.Process(pid)


async def _wait_child_exit(child: psutil.Process) -> None:
    deadline = Deadline.after(SYSTEM_TIMERS, _WAIT_S)
    while child.is_running():
        try:
            if child.status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        assert deadline.left() is not None, "the harness outlived its host"
        await asyncio.sleep(0.02)


async def test_real_session_seals_work_after_its_host_is_killed(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "host-death"
    spec = _real_spec(root, llm_override=_SLOW)
    spec_path = root / "launch.json"
    _ = spec_path.write_bytes(dump_launch_spec(spec))
    host = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).with_name("host_death_parent.py")),
        str(spec_path),
        cwd=str(spec.workspace),
        env=dict(spec.environment),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    child: psutil.Process | None = None
    try:
        child = await _host_child_identity(host)
        await _assert_real_turn_started(host, "9" * 64, inbox_id=1)
        host.kill()
        assert await _wait_real_exit(host) == -signal.SIGKILL
        await _wait_child_exit(child)
        assert _seal(spec).final and _seal(spec).stop_receipts
    finally:
        await _stop_real(host)
        if child is not None:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                assert not child.is_running()
