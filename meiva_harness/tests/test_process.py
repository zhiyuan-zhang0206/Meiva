"""The Meiva Harness process endpoint: ARP frames, consumed inputs, stop frames and exit."""

from __future__ import annotations

import asyncio
import io
import signal
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError

import psutil
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel

from base.api_contracts.harness.arp.commands import HarnessInput, SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ArpEvent,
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
    CompactFrame,
    InterruptFrame,
    MeivaPrompt,
    RecordBatch,
    RecordRequest,
    dump_command,
    dump_frame,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.host.host_capability_wire import (
    MemoryHit,
    MemorySearchRead,
    SearchMemory,
)
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.db.sqlite.schema import SchemaVersionError
from base.host.env.lifecycle import run_bounded
from base.host.env.process_lifecycle import ProcessKind
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_METADATA,
    CheckpointSeal,
)
from base.paths import chrome_mcp_socket, computer_mcp_socket, run_dir
from meiva.support.tests.host_sdk.host_sdk_stub import host_sdk_stub
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    read_meiva_harness_checkpoint,
)
from meiva_harness.lm.hosted_model import bind_harness_model
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.process import run_harness
from meiva_harness.record_wire import call_journal_path, database_path, read_records
from meiva_harness.runtime import build_slices, harness_environment
from meiva_harness.storage.record import ConsumedInput, record_consumed_inputs
from meiva_harness.storage.schema import CALL_JOURNAL_DB, MEIVA_HARNESS_DB
from meiva_harness.tests.consumed_inputs import consumed_input_keys
from meiva_harness.tests.fake_model import make_slow_model
from meiva_harness.tests.spec_fixture import MODEL, THREAD, make_launch_spec

_FAST = "meiva_harness.tests.fake_model:make_model"
_SLOW = "meiva_harness.tests.fake_model:make_slow_model"


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)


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


def _reader(raw: bytes, *, eof: bool = True) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    if eof:
        reader.feed_eof()
    return reader


def _binder(_spec: object, _slices: object, _catalog: object) -> BaseChatModel:
    from meiva_harness.tests.fake_model import make_model

    return make_model("claude-haiku-4-5-20251001")


class _SessionOutput(io.BytesIO):
    def __init__(self, reader: asyncio.StreamReader) -> None:
        super().__init__()
        self._reader = reader

    def write(self, buffer: object) -> int:
        if isinstance(buffer, bytes) and isinstance(parse_event(buffer), TurnCompleted):
            self._reader.feed_eof()
        return super().write(buffer)  # pyright: ignore[reportArgumentType]


async def test_process_completes_a_turn_and_records_consumed_inputs(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    key = "d" * 64
    reader = _reader(dump_command(_input_frame(key)), eof=False)
    output = _SessionOutput(reader)
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=_clock(),
        rng=seeded_rng(),
        reader=reader,
        output=output,
        bind_model=_binder,
    )
    assert code == 0
    frames = [parse_event(line) for line in output.getvalue().splitlines()]
    assert [frame.type for frame in frames[:4]] == [
        "session_started",
        "input_received",
        "turn_started",
        "input_in_context",
    ]
    assert any(isinstance(frame, TextDelta) and frame.turn_id == key for frame in frames)
    assert isinstance(frames[1], InputReceived) and frames[1].key == key
    result = frames[-1]
    assert isinstance(result, TurnCompleted)
    assert result.committed is not None
    assert result.committed.status == "completed"
    assert result.committed.ref.turn_id == "1"
    assert result.committed.inputs[0].inbox_id == 1
    assert result.committed.reply == "Meiva harness reply"
    request = RecordRequest(
        version=3,
        type="read_records",
        agent=spec.agent,
        thread_id=spec.thread_id,
        meiva_home=spec.meiva_home,
        input_keys=(key,),
        turn_refs=(result.committed.ref,),
    )
    batch = read_records(request)
    assert batch.turns == (result.committed,)

    _check_record_cli_without_credentials(spec, request, batch)


def _check_record_cli_without_credentials(
    spec: HarnessLaunchSpec, request: RecordRequest, batch: RecordBatch
) -> None:
    (turn,) = batch.turns
    assert turn.context is not None
    assert turn.context.used_tokens > 0
    assert turn.context.window_tokens
    assert spec.credentials_file is not None
    spec.credentials_file.unlink()
    cli = [sys.executable, "-I", "-m", "meiva_harness.cli"]
    checked = run_bounded(
        ProcessKind.MEIVA_HARNESS,
        [*cli, "--records"],
        15,
        input=dump_frame(request),
        capture_output=True,
    )
    assert checked.returncode == 0
    assert RecordBatch.model_validate_json(checked.stdout) == batch
    help_result = run_bounded(ProcessKind.MEIVA_HARNESS, [*cli, "--help"], 15, capture_output=True)
    assert help_result.returncode == 0
    assert b"--records" in help_result.stdout
    for invalid in (b"not-json\n", dump_frame(request).replace(b'"version":3', b'"version":4')):
        refused = run_bounded(
            ProcessKind.MEIVA_HARNESS,
            [*cli, "--records"],
            15,
            input=invalid,
            capture_output=True,
        )
        assert refused.returncode == 2
        assert not refused.stdout


async def test_process_rejects_wrong_harness_schema_before_accepting(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    database_path(spec.meiva_home, spec.agent).parent.mkdir(parents=True, exist_ok=True)
    replace(MEIVA_HARNESS_DB, version=2).ensure(
        database_path(spec.meiva_home, spec.agent), darwin=spec.darwin, timeout_s=1
    )
    before = database_path(spec.meiva_home, spec.agent).read_bytes()
    output = io.BytesIO()

    with pytest.raises(SchemaVersionError, match="SQLite schema version 2, expected 1"):
        _ = await run_harness(
            spec,
            executable=Path(sys.executable),
            clock=_clock(),
            rng=seeded_rng(),
            reader=_reader(dump_command(_input_frame("d" * 64))),
            output=output,
            bind_model=_binder,
        )

    assert output.getvalue() == b""
    assert database_path(spec.meiva_home, spec.agent).read_bytes() == before


async def test_a_session_starts_on_the_empty_file_a_killed_one_left(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    database = database_path(spec.meiva_home, spec.agent)
    database.parent.mkdir(parents=True)
    database.touch(mode=0o600)
    reader = _reader(dump_command(_input_frame("d" * 64)), eof=False)
    output = _SessionOutput(reader)
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=_clock(),
        rng=seeded_rng(),
        reader=reader,
        output=output,
        bind_model=_binder,
    )
    assert code == 0
    assert isinstance(parse_event(output.getvalue().splitlines()[-1]), TurnCompleted)


async def test_process_reports_unavailable_model_before_accepting(tmp_path: Path) -> None:
    reason = f"missing model credential ANTHROPIC_API_KEY for {MODEL}"
    spec = make_launch_spec(tmp_path, credentials={})
    output = io.BytesIO()
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=_clock(),
        rng=seeded_rng(),
        reader=_reader(dump_command(_input_frame("e" * 64))),
        output=output,
    )
    assert code == 1
    frames = [parse_event(line) for line in output.getvalue().splitlines()]
    assert len(frames) == 2
    assert isinstance(frames[0], SessionStarted)
    error = frames[1]
    assert isinstance(error, SessionFailed)
    assert error.stream_end is not None
    assert error.stream_end.reason is StreamEndReason.CONFIGURATION_ERROR
    assert error.error == reason


async def test_process_interrupts_a_running_turn_and_exits_after_drain(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    key = "f" * 64
    reader = _reader(dump_command(_input_frame(key)), eof=False)

    def slow_binder(_spec: object, _slices: object, _catalog: object) -> BaseChatModel:
        return make_slow_model("claude-haiku-4-5-20251001")

    async def interrupt() -> None:
        await asyncio.sleep(0.2)
        reader.feed_data(dump_command(InterruptFrame(turn_id=key)))

    output = _SessionOutput(reader)
    running = asyncio.create_task(
        run_harness(
            spec,
            executable=Path(sys.executable),
            clock=_clock(),
            rng=seeded_rng(),
            reader=reader,
            output=output,
            bind_model=slow_binder,
        )
    )
    await interrupt()
    code = await asyncio.wait_for(running, timeout=10)
    assert code == 0
    frames = [parse_event(line) for line in output.getvalue().splitlines()]
    assert frames[1].type == "input_received"
    result = frames[-1]
    assert isinstance(result, TurnCompleted)
    assert result.committed is not None
    assert result.committed.status == "interrupted"
    assert result.committed.inputs[0].inbox_id == 1


async def test_process_exits_without_work_on_empty_stdin(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    output = io.BytesIO()
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=_clock(),
        rng=seeded_rng(),
        reader=_reader(b""),
        output=output,
    )
    assert code == 0
    assert parse_event(output.getvalue()) == _started(spec)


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


async def _spawn_real(spec: HarnessLaunchSpec, spec_path: Path) -> asyncio.subprocess.Process:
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
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(spec.workspace),
        env=dict(spec.environment),
    )


async def _read_real_frame(
    process: asyncio.subprocess.Process, *, timeout: float = 15.0, all_events: bool = False
) -> ArpEvent:
    assert process.stdout is not None
    while True:
        line = await asyncio.wait_for(process.stdout.readline(), timeout=timeout)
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


async def _wait_real_exit(process: asyncio.subprocess.Process, timeout: float = 10.0) -> int:
    if process.stdin is not None:
        process.stdin.close()
    try:
        return await asyncio.wait_for(process.wait(), timeout=timeout)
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


async def test_real_process_rejects_unknown_frame_before_accept(tmp_path: Path) -> None:
    spec = _real_spec(tmp_path.resolve() / "before")
    process = await _spawn_real(spec, tmp_path.resolve() / "before.json")
    try:
        assert process.stdin is not None
        process.stdin.write(b'{"version":3,"command":{"type":"unknown"}}\n')
        await process.stdin.drain()
        frame = await _read_real_frame(process)
        assert isinstance(frame, SessionFailed)
        assert frame.stream_end is not None
        assert frame.stream_end.reason is StreamEndReason.PROTOCOL_ERROR
        assert await _wait_real_exit(process) != 0
    finally:
        await _stop_real(process)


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
        frame = await _read_real_frame(process, timeout=20.0)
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
        assert parse_event(await asyncio.wait_for(idle.stdout.read(), timeout=15)) == _started(spec)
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


def test_harness_environment_derives_the_sdk_socket_from_the_spec_field(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve() / "env"
    socket = root / "host-sdk.sock"
    spec = _real_spec(
        root,
        credentials={
            "ANTHROPIC_API_KEY": "model-secret",
            "BRAVE_API_KEY": "brave-secret",
            "JINA_API_KEY": "jina-secret",
        },
        host_sdk_socket=socket,
    )
    assert spec.credentials_file is not None
    environment = harness_environment(spec)
    assert environment == {**spec.environment, "MEIVA_HOST_SDK_SOCKET": str(socket)}
    assert "MEIVA_HOST_SDK_SOCKET" not in spec.environment
    assert environment["MEIVA_HOST_SDK_SOCKET"] == str(socket)
    for name in ("ANTHROPIC_API_KEY", "BRAVE_API_KEY", "JINA_API_KEY", "MEIVA_CLUSTER_SECRET"):
        assert name not in environment
    dumped = dump_launch_spec(spec).decode()
    for secret in ("model-secret", "brave-secret", "jina-secret"):
        assert secret not in dumped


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
        seen = False
        for _ in range(200):
            if database_path(spec.meiva_home, spec.agent).is_file():
                try:
                    with MEIVA_HARNESS_DB.read(
                        database_path(spec.meiva_home, spec.agent), timeout_s=2
                    ) as conn:
                        seen = consumed_input_keys(conn, (key,)) == frozenset({key})
                except (OSError, SQLiteError, ValueError):
                    seen = False
            if seen:
                break
            await asyncio.sleep(0.02)
        assert seen, "the non-final claim seal did not record consumed_inputs"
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


@pytest.mark.parametrize(
    ("settings", "ttl"),
    [({}, "1h"), ({"claude_cache_ttl": "5m"}, "5m")],
    ids=["default", "pinned"],
)
def test_the_turn_model_caches_for_the_agents_lifetime_setting(
    tmp_path: Path, settings: dict[str, object], ttl: str
) -> None:
    spec = _real_spec(
        tmp_path.resolve() / "ttl",
        llm_override="",
        credentials={"ANTHROPIC_API_KEY": "model-secret"},
        settings=settings,
    )
    llm = bind_harness_model(
        spec, build_slices(spec.settings), build_model_catalog(home=spec.meiva_home)
    )
    assert isinstance(llm, ChatAnthropic)
    assert llm.model_kwargs["cache_control"] == {"type": "ephemeral", "ttl": ttl}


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
        await _write_frame(
            process,
            _input_frame(first, inbox_id=1),
        )
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived)
        first_seen = False
        for _ in range(200):
            if database_path(spec.meiva_home, spec.agent).is_file():
                try:
                    with MEIVA_HARNESS_DB.read(
                        database_path(spec.meiva_home, spec.agent), timeout_s=2
                    ) as conn:
                        first_seen = consumed_input_keys(conn, (first,)) == frozenset({first})
                except (OSError, SQLiteError, ValueError):
                    first_seen = False
            if first_seen:
                break
            await asyncio.sleep(0.02)
        assert first_seen, "the first input was not recorded as consumed"
        await _write_frame(
            process,
            SteerCommand(generation=1, turn_id=first, input=_input_frame(second, inbox_id=2)),
        )
        accepted = await _read_real_frame(process)
        assert isinstance(accepted, InputReceived) and accepted.key == second
        Path(f"{gate}.0").touch()
        seen_both = False
        for _ in range(300):
            try:
                with MEIVA_HARNESS_DB.read(
                    database_path(spec.meiva_home, spec.agent), timeout_s=2
                ) as conn:
                    seen_both = consumed_input_keys(conn, (first, second)) == frozenset(
                        {first, second}
                    )
            except (OSError, SQLiteError, ValueError):
                seen_both = False
            if seen_both:
                break
            await asyncio.sleep(0.02)
        assert seen_both, "the steered input was not recorded before the final checkpoint"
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
    line = await asyncio.wait_for(host.stdout.readline(), 10)
    if line.startswith(b"{"):
        event = parse_event(line)
        assert isinstance(event, SessionStarted) and event.session_id == str(THREAD)
        line = await asyncio.wait_for(host.stdout.readline(), 10)
    pid, group, host_group = map(int, line.split())
    assert group == host_group == host.pid
    return psutil.Process(pid)


async def _wait_child_exit(child: psutil.Process) -> None:
    async with asyncio.timeout(12):
        while child.is_running():
            try:
                if child.status() == psutil.STATUS_ZOMBIE:
                    return
            except psutil.NoSuchProcess:
                return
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


@pytest.mark.parametrize(
    "damage",
    [
        "meiva_harness_checkpoints SET checkpoint = '{'",
        "meiva_harness_checkpoints SET metadata = 'null'",
        "consumed_inputs SET input_key = 'x' WHERE inbox_id != 2",
        "consumed_inputs SET checkpoint_id = '' WHERE inbox_id != 2",
    ],
)
async def test_a_damaged_row_hides_only_the_inputs_of_its_turn(tmp_path: Path, damage: str) -> None:
    spec, key, killed, absent = make_launch_spec(tmp_path), "a" * 64, "b" * 64, "c" * 64
    await _run_one_turn(spec, key)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    database = database_path(spec.meiva_home, spec.agent)
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        record_consumed_inputs(conn, (ConsumedInput(2, killed, at, "never-sealed", at),))
        changed = conn.execute(f"UPDATE {damage}")
        assert changed.rowcount > 0
    batch = _read_records(spec, key, killed, absent)
    [damaged] = batch.unreadable
    assert damaged.input_keys == (key,) and damaged.detail
    assert batch.turns == ()
    assert batch.consumed_without_final == (killed,)
    assert batch.missing_input_keys == (absent,)


@pytest.mark.parametrize("damage", ["one row", "the file"])
async def test_a_damaged_call_journal_hides_no_turn(tmp_path: Path, damage: str) -> None:
    spec, key, absent = make_launch_spec(tmp_path), "a" * 64, "c" * 64
    await _run_one_turn(spec, key)
    journal = call_journal_path(spec.meiva_home, spec.agent)
    whole = _read_records(spec, key, absent)
    assert whole.unreadable_calls is None
    if damage == "the file":
        for file in journal.parent.glob(f"{journal.name}-*"):
            file.unlink()
        _ = journal.write_bytes(b"not a database" * 100)
    else:
        with CALL_JOURNAL_DB.write(journal, darwin=False, timeout_s=1) as conn:
            _ = conn.execute(
                "INSERT INTO model_calls (call_id, input_key, call) VALUES ('damaged', ?, '{}')",
                (key,),
            )
    batch = _read_records(spec, key, absent)
    assert batch.unreadable_calls
    assert batch.calls == (() if damage == "the file" else whole.calls)
    assert [turn.input_keys for turn in batch.turns] == [(key,)]
    assert batch.unreadable == () and batch.missing_input_keys == (absent,)


async def _run_one_turn(spec: HarnessLaunchSpec, key: str) -> None:
    reader = _reader(dump_command(_input_frame(key)), eof=False)
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=_clock(),
        rng=seeded_rng(),
        reader=reader,
        output=_SessionOutput(reader),
        bind_model=_binder,
    )
    assert code == 0


def _read_records(spec: HarnessLaunchSpec, *keys: str) -> RecordBatch:
    """What the real `--records` command says of `keys`."""
    checked = run_bounded(
        ProcessKind.MEIVA_HARNESS,
        [sys.executable, "-I", "-m", "meiva_harness.cli", "--records"],
        15,
        input=dump_frame(
            RecordRequest(
                version=3,
                type="read_records",
                agent=spec.agent,
                thread_id=spec.thread_id,
                meiva_home=spec.meiva_home,
                input_keys=keys,
                turn_refs=(),
            )
        ),
        capture_output=True,
    )
    assert checked.returncode == 0, checked.stderr
    return RecordBatch.model_validate_json(checked.stdout)
