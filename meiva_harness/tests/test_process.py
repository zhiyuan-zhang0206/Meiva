"""The Meiva Harness in-process runner, launch configuration, and records/journal resilience."""

from __future__ import annotations

import asyncio
import io
import sys
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from base.api_contracts.harness.arp.commands import HarnessInput
from base.api_contracts.harness.arp.events import (
    InputReceived,
    SessionFailed,
    SessionStarted,
    StreamEndReason,
    TextDelta,
    TurnCompleted,
)
from base.api_contracts.harness.arp.jsonl import (
    InterruptFrame,
    MeivaPrompt,
    RecordBatch,
    RecordRequest,
    dump_command,
    dump_frame,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.db.sqlite.schema import SchemaVersionError
from base.host.env.lifecycle import run_bounded
from base.host.env.process_lifecycle import ProcessKind
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from meiva_harness.lm.hosted_model import bind_harness_model
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.process import run_harness
from meiva_harness.record_wire import call_journal_path, database_path, read_records
from meiva_harness.runtime import build_slices, harness_environment
from meiva_harness.storage.record import ConsumedInput, record_consumed_inputs
from meiva_harness.storage.schema import CALL_JOURNAL_DB, MEIVA_HARNESS_DB
from meiva_harness.tests.fake_model import make_slow_model
from meiva_harness.tests.spec_fixture import MODEL, make_launch_spec, write_memory_event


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


def _spec_with_settings(
    root: Path,
    *,
    llm_override: str = "",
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
        write_event=partial(write_memory_event, output),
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
        30,
        input=dump_frame(request),
        capture_output=True,
    )
    assert checked.returncode == 0
    assert RecordBatch.model_validate_json(checked.stdout) == batch
    for invalid in (b"not-json\n", dump_frame(request).replace(b'"version":3', b'"version":4')):
        refused = run_bounded(
            ProcessKind.MEIVA_HARNESS,
            [*cli, "--records"],
            30,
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
            write_event=partial(write_memory_event, output),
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
        write_event=partial(write_memory_event, output),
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
        write_event=partial(write_memory_event, output),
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
            write_event=partial(write_memory_event, output),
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


def test_harness_environment_derives_the_sdk_socket_from_the_spec_field(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve() / "env"
    socket = root / "host-sdk.sock"
    spec = _spec_with_settings(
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


@pytest.mark.parametrize(
    ("settings", "ttl"),
    [({}, "1h"), ({"claude_cache_ttl": "5m"}, "5m")],
    ids=["default", "pinned"],
)
def test_the_turn_model_caches_for_the_agents_lifetime_setting(
    tmp_path: Path, settings: dict[str, object], ttl: str
) -> None:
    spec = _spec_with_settings(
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


def test_grok_cache_route_follows_the_hosted_conversation(tmp_path: Path) -> None:
    spec = _spec_with_settings(
        tmp_path / "grok",
        credentials={"XAI_API_KEY": "fixture-grok-key"},
        settings={"llm_model": "grok-4.7"},
    ).model_copy(update={"model": "grok-4.7"})
    catalog = build_model_catalog(home=spec.meiva_home)

    def route(launch: HarnessLaunchSpec) -> str:
        llm = bind_harness_model(launch, build_slices(launch.settings), catalog)
        assert isinstance(llm, ChatOpenAI)
        assert llm.reasoning == {"effort": "high", "summary": "auto"}
        assert llm.default_headers is not None
        return llm.default_headers["x-grok-conv-id"]

    same = route(spec)
    assert same == route(spec)
    assert same != spec.thread_id
    assert same != route(spec.model_copy(update={"thread_id": "next-thread"}))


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


async def test_a_journal_that_cannot_be_opened_does_not_cost_the_turn(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    spec, key = make_launch_spec(tmp_path), "a" * 64
    call_journal_path(spec.meiva_home, spec.agent).mkdir(parents=True)

    await _run_one_turn(spec, key)

    batch = _read_records(spec, key)
    assert [turn.input_keys for turn in batch.turns] == [(key,)]
    errors = loguru_records.messages("ERROR")
    assert any("call journal cannot be opened" in message for message in errors)


async def _run_one_turn(spec: HarnessLaunchSpec, key: str) -> None:
    reader = _reader(dump_command(_input_frame(key)), eof=False)
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=_clock(),
        rng=seeded_rng(),
        reader=reader,
        write_event=partial(write_memory_event, _SessionOutput(reader)),
        bind_model=_binder,
    )
    assert code == 0


def _read_records(spec: HarnessLaunchSpec, *keys: str) -> RecordBatch:
    """What the real `--records` command says of `keys`."""
    checked = run_bounded(
        ProcessKind.MEIVA_HARNESS,
        [sys.executable, "-I", "-m", "meiva_harness.cli", "--records"],
        30,
        input=dump_frame(
            RecordRequest(
                version=3,
                type="read_records",
                agent=spec.agent,
                thread_id=spec.thread_id,
                meiva_home=spec.meiva_home,
                input_keys=keys,
                turn_refs=(),
                after_seq=0,
            )
        ),
        capture_output=True,
    )
    assert checked.returncode == 0, checked.stderr
    return RecordBatch.model_validate_json(checked.stdout)
