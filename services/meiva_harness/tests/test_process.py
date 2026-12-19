"""The Meiva Harness process endpoint: ARP frames, consumed inputs, stop frames and exit."""

from __future__ import annotations

import asyncio
import io
import json
from datetime import UTC, datetime
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.db.sqlite.write import read_transaction
from base.lm.catalog.provider_keys import ProviderKeys
from services.meiva_harness.model import BoundModel
from services.meiva_harness.process import run_harness
from services.meiva_harness.protocol import (
    ErrorFrame,
    InputFrame,
    InterruptFrame,
    ResultFrame,
    dump_frame,
    input_uuid,
    parse_harness_frame,
)
from services.meiva_harness.record import consumed_input_keys, read_harness_result
from services.meiva_harness.tests.fake_model import make_slow_model
from services.meiva_harness.tests.spec_fixture import THREAD, make_launch_spec


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)


def _input_frame(key: str, *, inbox_id: int = 1) -> InputFrame:
    return InputFrame(
        input_key=key,
        input_uuid=input_uuid(key),
        inbox_id=inbox_id,
        text="hello harness",
        source="user",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        claimed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _reader(raw: bytes, *, eof: bool = True) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    if eof:
        reader.feed_eof()
    return reader


def _binder(_spec: object, _slices: object, _catalog: object) -> BoundModel:
    from services.meiva_harness.tests.fake_model import make_model

    return BoundModel(make_model("claude-haiku-4-5-20251001"), ProviderKeys({}))


async def test_process_completes_a_turn_and_records_consumed_inputs(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    key = "d" * 64
    reader = _reader(dump_frame(_input_frame(key)))
    output = io.BytesIO()
    code = await run_harness(
        spec,
        clock=_clock(),
        rng=seeded_rng(),
        reader=reader,
        output=output,
        bind_model=_binder,
    )
    assert code == 0
    frames = [parse_harness_frame(line) for line in output.getvalue().splitlines()]
    assert len(frames) == 2
    assert frames[0].type == "accepted" and frames[0].input_keys == (key,)
    result = frames[1]
    assert isinstance(result, ResultFrame)
    assert result.status == "completed"
    assert result.inbox_id == 1 and result.turn == 1
    assert result.input_keys == (key,)
    with read_transaction(spec.database, timeout_s=1) as conn:
        assert consumed_input_keys(conn, (key,)) == frozenset({key})
        _, reply = read_harness_result(
            conn,
            session_id=str(THREAD),
            provider_turn_id="1",
            evidence_ref=json.dumps(
                {"checkpoint_id": result.checkpoint_id, "inbox_id": result.inbox_id}
            ),
        )
    assert reply == "Meiva harness reply"


async def test_process_reports_unavailable_model_before_accepting(tmp_path: Path) -> None:
    reason = "missing model credential ANTHROPIC_API_KEY for x"
    spec = make_launch_spec(tmp_path, model_unavailable_reason=reason)
    output = io.BytesIO()
    code = await run_harness(
        spec,
        clock=_clock(),
        rng=seeded_rng(),
        reader=_reader(dump_frame(_input_frame("e" * 64))),
        output=output,
    )
    assert code == 0
    frames = [parse_harness_frame(line) for line in output.getvalue().splitlines()]
    assert len(frames) == 1
    error = frames[0]
    assert isinstance(error, ErrorFrame)
    assert (error.phase, error.detail) == ("before_accept", reason)


async def test_process_interrupts_a_running_turn_and_exits_after_drain(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    key = "f" * 64
    reader = _reader(dump_frame(_input_frame(key)), eof=False)

    def slow_binder(_spec: object, _slices: object, _catalog: object) -> BoundModel:
        return BoundModel(make_slow_model("claude-haiku-4-5-20251001"), ProviderKeys({}))

    async def interrupt() -> None:
        await asyncio.sleep(0.2)
        reader.feed_data(dump_frame(InterruptFrame()))

    output = io.BytesIO()
    running = asyncio.create_task(
        run_harness(
            spec,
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
    frames = [parse_harness_frame(line) for line in output.getvalue().splitlines()]
    assert frames[0].type == "accepted"
    result = frames[-1]
    assert isinstance(result, ResultFrame)
    assert result.status == "interrupted"
    assert result.inbox_id == 1


async def test_process_exits_without_work_on_empty_stdin(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    output = io.BytesIO()
    code = await run_harness(
        spec,
        clock=_clock(),
        rng=seeded_rng(),
        reader=_reader(b""),
        output=output,
    )
    assert code == 0
    assert output.getvalue() == b""
