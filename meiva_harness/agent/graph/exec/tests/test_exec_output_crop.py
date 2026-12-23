from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from meiva_harness.agent.graph.exec import output
from meiva_harness.agent.graph.exec.output import OutputLimits


@pytest.fixture
def archive_dir(limits: OutputLimits) -> Path:
    return limits.archive_dir


def _output(count: int = 340, repeats: int = 9) -> str:
    return "".join(f"line {index:03d} {'content ' * repeats}\n" for index in range(count))


def test_default_crop_keeps_25_lines_at_each_end_and_recoverable_body(
    archive_dir: Path, limits: OutputLimits, output_now: datetime
):
    body = _output()
    wrapped = output.wrap_code_output(
        body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text

    assert "line 024 " in wrapped
    assert "line 025 " not in wrapped
    assert "line 314 " not in wrapped
    assert "line 315 " in wrapped
    assert "line 339 " in wrapped
    files = list(archive_dir.glob("crop_*.txt"))
    assert len(files) == 1
    assert str(files[0]) in wrapped
    assert files[0].read_text() == body
    assert len(wrapped) < len(body)


def test_referenced_archive_is_kept_when_budget_is_full(
    archive_dir: Path,
    limits: OutputLimits,
    output_now: datetime,
):
    body = _output()
    limits = replace(
        limits, crop=replace(limits.crop, exec_output_crop_archive_max_bytes=len(body.encode()))
    )
    first = output.wrap_code_output(
        body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text
    archive = next(archive_dir.glob("crop_*.txt"))
    second_body = body.replace("content", "another")
    second = output.wrap_code_output(
        second_body,
        referenced_messages=[HumanMessage(content=first)],
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text
    assert second_body in second
    assert archive.read_text() == body
    assert list(archive_dir.glob("crop_*.txt")) == [archive]


def test_unreferenced_archive_is_evicted_under_byte_budget(
    archive_dir: Path,
    limits: OutputLimits,
    output_now: datetime,
):
    body = _output()
    limits = replace(
        limits, crop=replace(limits.crop, exec_output_crop_archive_max_bytes=len(body.encode()))
    )
    output.wrap_code_output(
        body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    )
    old = next(archive_dir.glob("crop_*.txt"))
    second_body = body.replace("content", "changed")
    second = output.wrap_code_output(
        second_body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text
    assert not old.exists()
    files = list(archive_dir.glob("crop_*.txt"))
    assert len(files) == 1
    assert files[0].read_text() == second_body
    assert str(files[0]) in second


def test_reasoning_reference_protects_archive(
    archive_dir: Path,
    limits: OutputLimits,
    output_now: datetime,
):
    body = _output()
    limits = replace(
        limits, crop=replace(limits.crop, exec_output_crop_archive_max_bytes=len(body.encode()))
    )
    output.wrap_code_output(
        body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    )
    archive = next(archive_dir.glob("crop_*.txt"))
    message = AIMessage(
        content=[{"type": "reasoning", "summary": [{"type": "summary_text", "text": str(archive)}]}]
    )
    second_body = body.replace("content", "another")
    wrapped = output.wrap_code_output(
        second_body,
        referenced_messages=[message],
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text
    assert archive.exists()
    assert second_body in wrapped


def test_threshold_short_lines_and_single_line_do_not_create_archive(
    archive_dir: Path, limits: OutputLimits, output_now: datetime
):
    body = _output(300)
    assert (
        body
        in output.wrap_code_output(
            body,
            limits=limits,
            now=output_now,
            elapsed_seconds=1.0,
        ).text
    )
    assert not archive_dir.exists()


def test_byte_trigger_crops_multibyte_text_below_char_and_line_triggers(
    archive_dir: Path, limits: OutputLimits, output_now: datetime
):
    body = "".join(f"line {index:03d} {'\u6d4b' * 100}\n" for index in range(250))
    assert len(body) <= 64 * 1024 < len(body.encode("utf-8"))
    wrapped = output.wrap_code_output(
        body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text
    assert "line 024 " in wrapped
    assert "line 025 " not in wrapped
    assert "line 224 " not in wrapped
    assert "line 225 " in wrapped
    files = list(archive_dir.glob("crop_*.txt"))
    assert len(files) == 1
    assert files[0].read_text() == body


def test_unavailable_archive_storage_keeps_body_without_false_recovery_path(
    archive_dir: Path,
    limits: OutputLimits,
    output_now: datetime,
):
    archive_dir.write_text("a file where the archive directory should be")
    body = _output()
    wrapped = output.wrap_code_output(
        body,
        limits=limits,
        now=output_now,
        elapsed_seconds=1.0,
    ).text
    assert body in wrapped
    assert "full output at" not in wrapped
    assert archive_dir.read_text() == "a file where the archive directory should be"
