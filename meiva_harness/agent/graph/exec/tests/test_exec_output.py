"""meiva_harness/agent/graph/exec/output.py's wrap_code_output pure function test.

`wrap_code_output` is the envelope fed to LLM — agent relies on "Code execution output" prefix to identify subprocess feedback. Anchor format; changing one side will red the other side test.

`output` single param = subprocess stdout + stderr merged stream (`stderr=STDOUT`, equivalent shell 2>&1), preserves real timing order; no longer separate stdout / stderr.
return code not in envelope — framework internal signal (42 / 43) goes via ToolMessage metadata.

Timestamp is supplied by the composition caller; tests pass fixed rendered text.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from langchain_core.messages import BaseMessage, ToolMessage

from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.graph.exec.node import dispatch_exec_result
from meiva_harness.agent.graph.exec.output import OutputLimits, wrap_code_output

_TIMESTAMP = "[2026-05-06 Wed 14:32:05]"
_TS = _TIMESTAMP  # shorthand


def test_wrap_code_output_no_output_marker_when_empty(limits: OutputLimits, output_now: datetime):
    """When output is empty, show '(no output)' — explicitly tell agent code ran but produced no output (avoid empty envelope making LLM mistakenly think exec failed/didn't run)."""
    out = wrap_code_output(
        "",
        limits=limits,
        now=output_now,
        timestamp=_TS,
        elapsed_seconds=1.0,
    ).text
    assert "Code execution output" in out
    assert "(no output)" in out
    assert _TS in out


def test_wrap_code_output_truncates_keeps_both_ends_and_writes_file(
    limits: OutputLimits,
    output_now: datetime,
):
    """Exceeds exec_output_max_chars → keep head + tail, cut middle, full output written to tmp file and path reported.
    Head carries help() overview / overview, tail carries error / result, both ends must survive."""
    limit = 1000
    head_marker = "HEAD_START"
    tail_marker = "TAIL_END"
    big = head_marker + ("X" * 5000) + ("M" * (limit * 3)) + ("Y" * 5000) + tail_marker
    out = wrap_code_output(
        big,
        limits=replace(limits, max_chars=limit),
        now=output_now,
        timestamp=_TS,
        elapsed_seconds=1.0,
    ).text

    assert head_marker in out, "head must be preserved (help overview at start)"
    assert tail_marker in out, "tail must be preserved (error / result usually at end)"
    assert "M" * (limit * 3) not in out, "middle should be cut"
    assert "output truncated" in out and "omitted" in out, (
        "marker indicates truncation + how much omitted"
    )

    # path is reported, and the file holds the complete output
    files = list(limits.archive_dir.glob("exec_*.txt"))
    assert len(files) == 1
    assert str(files[0]) in out, "complete output path must be reported to agent"
    assert files[0].read_text(encoding="utf-8") == big


def test_an_overflow_that_cannot_be_archived_still_reaches_the_agent(
    limits: OutputLimits,
    output_now: datetime,
):
    """The code already ran, so a full or unwritable disk must not cost its result (or the
    session: an error out of the exec node ends it). The text promises no recovery path."""
    limits.archive_dir.write_text("a file where the archive directory should be")
    out = wrap_code_output(
        "HEAD" + "M" * 5000 + "TAIL",
        limits=replace(limits, max_chars=1000),
        now=output_now,
        elapsed_seconds=1.0,
    ).text

    assert "HEAD" in out and out.endswith("TAIL\n")
    assert "M" * 1000 not in out
    assert "output truncated: 5,008 chars total" in out
    assert "could not be archived" in out
    assert str(limits.archive_dir / "exec_") not in out and "read or grep" not in out


def test_wrap_code_output_overflow_files_pruned_to_keep_limit(
    limits: OutputLimits,
    output_now: datetime,
):
    """Same agent repeatedly overflows keeps only recent N, prevents workspace infinite pile-up."""
    for second in range(22):
        wrap_code_output(
            "Z" * 2000,
            limits=replace(limits, max_chars=100),
            now=output_now + timedelta(seconds=second),
            timestamp=_TS,
            elapsed_seconds=1.0,
        )
    files = list(limits.archive_dir.glob("exec_*.txt"))
    assert len(files) == 20, "only keep the most recent 20 overflow archives"


def test_an_overflow_archive_the_context_names_outlives_the_ring(
    limits: OutputLimits, output_now: datetime
):
    """The inline text only points at the archive, so evicting one the agent can still
    read about would lose the middle of that output for good."""
    limits = replace(limits, max_chars=100)
    body = "first" + "Z" * 2000
    first = wrap_code_output(body, limits=limits, now=output_now, elapsed_seconds=1.0).text
    (archive,) = limits.archive_dir.glob("exec_*.txt")
    os.utime(archive, (1, 1))

    def overflow(second: int, context: list[BaseMessage]) -> None:
        wrap_code_output(
            "Z" * 2000,
            limits=limits,
            now=output_now + timedelta(seconds=second),
            elapsed_seconds=1.0,
            referenced_messages=context,
        )

    for second in range(1, 25):
        overflow(second, [ToolMessage(content=first, tool_call_id="tc-1")])
    assert archive.read_text(encoding="utf-8") == body
    assert len(list(limits.archive_dir.glob("exec_*.txt"))) == 21

    overflow(25, [])
    assert not archive.exists(), "compaction dropped the reference, so the ring applies again"


# ── A crashed exec with empty output must never read as "(no output)" ──


def _boot_crash(exc: Exception, code_reached: bool | None) -> object:
    from meiva_harness.agent.graph.exec._result import ExecCrashed

    return ExecCrashed(output="", exc=exc, full_traceback=None, code_reached=code_reached)


def _dispatch(
    result: object, limits: OutputLimits, now: datetime, agent_id: int = 7
) -> tuple[bool, str]:
    plan, envelope = dispatch_exec_result(
        result,  # type: ignore[arg-type]
        agent_uuid(agent_id),
        elapsed_seconds=1.0,
        timestamp=None,
        referenced_messages=(),
        limits=limits,
        now=now,
    )
    return plan.halted, envelope.text


def test_dispatch_boot_crash_emits_the_boot_failed_event(
    loguru_records: LogRecords, limits: OutputLimits, output_now: datetime
) -> None:
    """A boot-phase failure (code_reached=False) emits the WARNING
    exec_child_boot_failed event the alert rule reads; the unknown case does not."""
    from meiva_harness.agent.graph.exec._result import ExecChildError

    boot_exc = ExecChildError("RuntimeError", "down", None)
    _dispatch(_boot_crash(boot_exc, False), limits, output_now, agent_id=42)
    (boot,) = loguru_records.extras(event="exec_child_boot_failed", level="WARNING")
    assert boot["agent_id"] == agent_uuid(42)
    assert boot["exc_type"] == "RuntimeError"
    assert boot["exc_msg"] == "down"

    loguru_records.clear()
    unknown_exc = ExecChildError("exec_subprocess_aborted", "gone", None)
    _dispatch(_boot_crash(unknown_exc, None), limits, output_now, agent_id=42)
    assert not loguru_records.extras(event="exec_child_boot_failed")


def test_dispatch_aborted_subprocess_surfaces_returncode_to_agent_and_telemetry(
    loguru_records: LogRecords,
    limits: OutputLimits,
    output_now: datetime,
) -> None:
    from meiva_harness.agent.graph.exec._child_boundary import result_from_payload

    expected_detail = "returncode=-9 [SIGKILL]"
    result = result_from_payload(
        "",
        None,
        cancelled=False,
        timed_out=False,
        returncode=-9,
    )
    halted, text = _dispatch(result, limits, output_now, agent_id=42)

    assert halted is False
    assert "exec_subprocess_aborted:" in text
    assert "the exec child exited without writing a result envelope" in text
    assert expected_detail in text

    (failed,) = loguru_records.extras(event="exec_failed", message=expected_detail)
    assert expected_detail in str(failed["body"])


def test_dispatch_aborted_subprocess_is_told_after_its_partial_output(
    limits: OutputLimits, output_now: datetime
) -> None:
    from meiva_harness.agent.graph.exec._child_boundary import result_from_payload

    result = result_from_payload(
        "row 1\nrow 2", None, cancelled=False, timed_out=False, returncode=-9
    )
    _, text = _dispatch(result, limits, output_now)

    assert "row 1\nrow 2\n[exec crashed: " in text
    assert "returncode=-9 [SIGKILL]" in text
    assert "no output was recovered" not in text


@pytest.mark.parametrize(
    ("kind", "status", "halted"),
    [("done", "completed", False), ("cancelled", "cancelled", True)],
)
def test_dispatch_reports_status_and_body_start(
    kind: str, status: str, halted: bool, limits: OutputLimits, output_now: datetime
) -> None:
    from meiva_harness.agent.graph.exec._result import ExecCancelled, ExecDone

    results: dict[str, object] = {
        "done": ExecDone(output="o\n"),
        "cancelled": ExecCancelled(output="o\n"),
    }
    plan, envelope = dispatch_exec_result(
        results[kind],  # type: ignore[arg-type]
        agent_uuid(7),
        elapsed_seconds=113.0,
        timestamp=None,
        referenced_messages=(),
        limits=limits,
        now=output_now,
    )
    assert (plan.halted, plan.status.value) == (halted, status)
    assert envelope.text[envelope.body_start :].startswith("o\n")
    assert envelope.text.startswith("Code execution output after running for 1min 53s")
