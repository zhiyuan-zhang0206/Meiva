"""Accumulation-time byte cap on exec output, and its contract with the
downstream `output.py` envelope.

Two caps guard one stream. `StreamingTextIO` bounds the buffer WHILE the
agent's code runs (a runaway `print` loop must not grow the agent process until
it is OOM-killed); `wrap_code_output` / `truncate_both_ends` bound what reaches
the LLM AFTER the exec finished. This module pins that they agree: the first cap
keeps both ends so the second still has both ends to render, the true produced
length survives into the banner and the instrumentation log line, and the
overflow archive stops claiming to hold the full output once the middle is gone.

The other half of the contract — that the run is truncated, never killed — is
pinned end-to-end through `run_on_exec_host` (the budget lives in the
parent's accumulator; the child ships raw chunks).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import UUID

from agent.execution.tests.launch import EXEC_TEST_SETTINGS
from agent.graph.exec._result import StreamCap
from agent.graph.exec._stream import StreamingTextIO
from agent.graph.exec.output import OutputLimits, wrap_code_output
from agent.graph.exec.tests.process_inputs import real_parent
from base.log.tests.log_records import LogRecords
from meiva.tests.fixtures.pin_agent import exec_context

# ---------------------------------------------------------------------------
# The accumulator: head + rolling tail under a fixed budget
# ---------------------------------------------------------------------------


def test_uncapped_output_is_returned_byte_for_byte() -> None:
    """Under the budget the accumulator is transparent — no marker, no cap
    record. Every existing caller sees exactly what the code printed."""
    stream = StreamingTextIO(max_chars=1000)
    stream.write("hello\n")
    stream.write("world\n")

    assert stream.getvalue() == "hello\nworld\n"
    assert stream.cap() is None


def test_cap_keeps_head_and_tail_and_drops_the_middle() -> None:
    """Past the budget the first half is pinned and the last half rolls, with an
    explicit marker where the middle went — the same head+tail discipline the
    downstream envelope uses, so the two layers stay renderable together."""
    budget = 1000
    stream = StreamingTextIO(max_chars=budget)
    stream.write("HEAD_START")
    stream.write("M" * 50_000)
    stream.write("TAIL_END")

    value = stream.getvalue()
    assert value.startswith("HEAD_START")
    assert value.endswith("TAIL_END")
    assert "M" * 1000 not in value, "the middle must be dropped, not merely marked"
    assert "dropped here DURING execution" in value
    # Retained text is the budget plus the (short, fixed) marker — bounded no
    # matter how much the code printed.
    assert len(value) < budget + 300, f"retained {len(value)} chars for a {budget} budget"


def test_cap_keeps_counting_the_true_produced_length() -> None:
    """The dropped middle is gone from memory but not from the accounting: the
    `StreamCap` carries what the code actually produced, which is what the
    envelope's banner and the instrumentation log line report."""
    stream = StreamingTextIO(max_chars=100)
    for _ in range(500):
        stream.write("0123456789")

    cap = stream.cap()
    assert cap == StreamCap(produced_chars=5000, budget_chars=100)
    assert f"{5000:,} chars produced in total" in stream.getvalue()


def test_rolling_tail_keeps_the_most_recent_writes() -> None:
    """The tail is a rolling window, so the last thing the code printed — the
    result, or the traceback that explains the run — always survives even
    though everything before it was dropped."""
    stream = StreamingTextIO(max_chars=100)
    for i in range(1000):
        stream.write(f"line {i}\n")

    value = stream.getvalue()
    assert "line 999\n" in value
    assert "line 500\n" not in value


def test_a_single_oversized_write_is_sliced_not_dropped_whole() -> None:
    """One `print(huge_blob)` is the motivating accident. Its tail end must
    still land in the window rather than the whole write being discarded for
    not fitting."""
    stream = StreamingTextIO(max_chars=100)
    stream.write("h" * 10)
    stream.write("B" * 100_000 + "LAST")

    value = stream.getvalue()
    assert value.startswith("h" * 10)
    assert value.endswith("LAST")
    assert stream.cap() is not None


# ---------------------------------------------------------------------------
# Compatibility with the downstream truncate / overflow envelope
# ---------------------------------------------------------------------------


def test_envelope_still_has_both_ends_after_the_accumulation_cap(
    limits: OutputLimits, output_now: datetime
) -> None:
    """The compatibility contract: the accumulator keeps budget/2 at each end
    and `truncate_both_ends` slices max_chars/2 off each end, so with the
    budget >= the inline cap the envelope's head comes entirely out of the
    kept head and its tail entirely out of the kept tail."""
    stream = StreamingTextIO(max_chars=2000)
    stream.write("HEAD_START")
    stream.write("M" * 100_000)
    stream.write("TAIL_END")

    out = wrap_code_output(
        stream.getvalue(),
        stream_cap=stream.cap(),
        limits=replace(limits, max_chars=1000),
        now=output_now,
        elapsed_seconds=1.0,
    ).text

    assert "HEAD_START" in out, "head must survive both caps"
    assert "TAIL_END" in out, "tail must survive both caps"
    assert "output truncated" in out and "omitted" in out


def test_envelope_banner_reports_the_true_produced_length(
    limits: OutputLimits, output_now: datetime
) -> None:
    """Without this the agent reads the capped length as the real one and has no
    idea how much output it actually generated."""
    stream = StreamingTextIO(max_chars=2000)
    stream.write("X" * 250_000)

    out = wrap_code_output(
        stream.getvalue(),
        stream_cap=stream.cap(),
        limits=replace(limits, max_chars=1000),
        now=output_now,
        elapsed_seconds=1.0,
    ).text

    assert f"{250_000:,} chars produced" in out
    assert "the dropped middle is unrecoverable" in out
    assert "full output at" not in out, "the archive no longer holds the full output"


def test_envelope_still_promises_the_full_output_when_uncapped(
    limits: OutputLimits, output_now: datetime
) -> None:
    """The uncapped path is unchanged: the archive really is complete, so the
    banner keeps saying so (and the meiva_code plugin's reuse of
    `truncate_both_ends` keeps its wording)."""
    big = "HEAD_START" + ("M" * 5000) + "TAIL_END"
    out = wrap_code_output(
        big,
        limits=replace(limits, max_chars=1000),
        now=output_now,
        elapsed_seconds=1.0,
    ).text

    assert "full output at" in out
    assert "produced" not in out
    (archived,) = list(limits.archive_dir.glob("exec_*.txt"))
    assert archived.read_text(encoding="utf-8") == big


def test_overflow_archive_says_it_is_not_the_full_output(
    limits: OutputLimits, output_now: datetime
) -> None:
    """An agent that greps the archive and finds nothing must be able to tell
    "never printed" from "dropped mid-run" — otherwise the miss reads as proof."""
    stream = StreamingTextIO(max_chars=2000)
    stream.write("X" * 250_000)

    wrap_code_output(
        stream.getvalue(),
        stream_cap=stream.cap(),
        limits=replace(limits, max_chars=1000),
        now=output_now,
        elapsed_seconds=1.0,
    )

    (archived,) = list(limits.archive_dir.glob("exec_*.txt"))
    text = archived.read_text(encoding="utf-8")
    assert text.startswith("[archive note:")
    assert "NOT the full output" in text
    assert f"{250_000:,} chars were produced" in text
    assert len(text) < 3000, "the archive inherits the accumulation bound"


def test_instrumentation_logs_the_true_length_not_the_capped_one(
    limits: OutputLimits,
    output_now: datetime,
    loguru_records: LogRecords,
) -> None:
    """`[exec output chars]` is how max_chars gets tuned from a real
    distribution. Fed the capped length it would report the budget forever and
    the runaway execs would be invisible in the data."""
    stream = StreamingTextIO(max_chars=2000)
    stream.write("X" * 250_000)
    wrap_code_output(
        stream.getvalue(),
        stream_cap=stream.cap(),
        limits=replace(limits, max_chars=1000),
        now=output_now,
        elapsed_seconds=1.0,
    )

    assert [r["extra"]["n"] for r in loguru_records if "n" in r["extra"]] == [250_000]


# ---------------------------------------------------------------------------
# End to end: truncate and continue, never kill
# ---------------------------------------------------------------------------


async def test_runaway_print_loop_is_truncated_and_the_run_completes(tmp_path: Path) -> None:
    """The whole point of truncate-over-kill: a runaway loop comes back as a
    normal `ExecDone` with bounded output and an explicit marker, so the model
    stays in the loop and can self-correct. The exec result taxonomy is
    unchanged — no new failure kind."""
    from agent.graph.exec._exec_host import RunIds, run_on_exec_host
    from agent.graph.exec.node import ExecDone
    from agent.graph.exec.tests.exec_host import live_exec_host

    budget = 5000
    # The submitter receives this budget explicitly; the Execution Host forwards raw chunks.

    async with live_exec_host() as host:
        result, _payload = await run_on_exec_host(
            code="for i in range(20000): print('spam', i)\nprint('DONE_MARKER')",
            context=exec_context(1),
            cancel_event=asyncio.Event(),
            timeout=60.0,
            accumulation_max_chars=budget,
            parent=real_parent(),
            runner=host.link,
            exec_dir=tmp_path / "exec",
            ids=RunIds(UUID(int=3), UUID(int=1), UUID(int=2)),
            settings=EXEC_TEST_SETTINGS,
        )

    assert isinstance(result, ExecDone), f"the run must not be killed, got {type(result).__name__}"
    assert result.stream_cap is not None, "the cap must have engaged"
    assert result.stream_cap.produced_chars > 100_000
    assert len(result.output) < budget + 300, f"output not bounded: {len(result.output)} chars"
    assert result.output.startswith("spam 0\n"), "the head is pinned"
    assert "DONE_MARKER" in result.output, "the loop ran to completion, the tail proves it"
    assert "dropped here DURING execution" in result.output
