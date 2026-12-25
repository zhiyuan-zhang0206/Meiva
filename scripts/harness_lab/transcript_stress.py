"""Stress and replay runner for synthetic and external giant transcript datasets.

Drives Meiva's production transcript readers and real SQLite ``agent.db`` (``TimelineStoreV4``).
Never prints raw transcript contents or anomaly detail text.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
import tracemalloc
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from base.api_contracts.agent_contract import Harness
from base.host.boundary.options import options
from base.lm.harness.antigravity.transcript.input_store import inputs_path
from base.lm.harness.antigravity.transcript.snapshot import IncrementalTranscriptReader
from base.lm.harness.antigravity.transcript.window import EntryParser as AgyEntryParser
from base.lm.harness.claude.transcript.window import EntryParser as ClaudeEntryParser
from base.lm.harness.codex.transcript.window import EntryParser as CodexEntryParser
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    ClaudeRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    MAX_RECOVERY_BYTES,
    CodexRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_reading import (
    FollowedRecord,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.external_bridge.core.antigravity_record import (
    AntigravityRecord,
    DescendantTranscriptTracker,
    KnownInputs,
)
from meiva_meta_harness.external_bridge.core.claude.record import ClaudeRecord
from scripts.harness_lab.stress.scorecard import (
    CaseMeasurements,
    CaseScore,
    PaginationScore,
    StressReport,
    build_case_score,
    format_json,
    format_markdown,
)
from scripts.harness_lab.stress.stream_io import (
    BASE_TIME,
    append_codex_turn,
    catch_up_subagents,
    copy_subagents,
    count_rows_and_max_line,
    empty_span_rows,
    extract_claude_session_id,
    extract_codex_session_id,
    extract_last_agy_step,
    follow_counting,
    open_agent_db,
    stream_into_agent_db,
)
from scripts.harness_lab.synthetic_giants import (
    Scale,
    append_agy_probe_turn,
    append_claude_probe_turn,
    generate_synthetic_dataset,
    populate_timeline_v4_deep,
    scale_params,
)
from scripts.harness_lab.transcript_dataset import (
    TranscriptCase,
    load_dataset,
    resolve_dataset_source,
)

__all__ = [
    "CaseScore",
    "PaginationScore",
    "StressReport",
    "format_json",
    "format_markdown",
    "main",
    "run_case",
    "run_dataset_suite",
    "run_pagination_benchmark",
    "run_synthetic_suite",
]

_TAIL_GUARD_BYTES = 64 * 1024  # _TAIL_BYTES in record_reading.py
_APPEND_READ_SLACK = 16 * 1024


def _run_claude_case(case: TranscriptCase, work_dir: Path) -> CaseScore:
    failures: list[str] = []
    byte_size = case.path.stat().st_size
    row_count, max_line = count_rows_and_max_line(case.path)
    session_id = extract_claude_session_id(case.path)
    copy_path = work_dir / f"{session_id}.jsonl"
    _ = shutil.copyfile(case.path, copy_path)
    sub_dir = work_dir / session_id / "subagents"
    sub_count, sub_bytes = copy_subagents(case.subagents, sub_dir)

    tracemalloc.start()
    t0 = time.perf_counter()
    held, _ = follow_counting(None, copy_path, (), lambda: ClaudeRecordReader(session_id, ()))
    cold_turns = len(held.reader.context(rows=empty_span_rows()).ledger.turns)
    stream = stream_into_agent_db(
        copy_path,
        work_dir / "agent.db",
        harness=Harness.CLAUDE_CODE,
        parser_factory=ClaudeEntryParser,
    )
    bridge_record = ClaudeRecord(copy_path, session_id)
    while not bridge_record.at_end:
        _ = bridge_record.read()
    sub_first = catch_up_subagents(sub_dir, failures) if sub_count > 0 else None
    cold_duration = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    inc_input_id = "stress-inc-claude-001"
    delta_bytes = append_claude_probe_turn(copy_path, session_id, inc_input_id)
    inc_t0 = time.perf_counter()
    held, inc_bytes_read = follow_counting(
        held, copy_path, (inc_input_id,), lambda: ClaudeRecordReader(session_id, (inc_input_id,))
    )
    inc_duration = time.perf_counter() - inc_t0
    inc_rows = len(bridge_record.read())
    held, idem_bytes_read = follow_counting(
        held, copy_path, (inc_input_id,), lambda: ClaudeRecordReader(session_id, (inc_input_id,))
    )
    idem_rows = len(bridge_record.read())
    if inc_bytes_read > delta_bytes + _TAIL_GUARD_BYTES + _APPEND_READ_SLACK:
        failures.append(f"incremental_read_not_o_delta({inc_bytes_read}>{delta_bytes})")
    if inc_rows < 1:
        failures.append("incremental_append_produced_zero_rows")
    if idem_rows != 0:
        failures.append(f"idempotent_reread_wrote_{idem_rows}")

    return build_case_score(
        CaseMeasurements(
            case_id=case.id,
            harness=case.harness,
            expected_min_turns=case.expected_min_turns,
            byte_size=byte_size,
            row_count=row_count,
            max_line=max_line,
            turn_count=cold_turns,
            cold_duration_s=cold_duration,
            peak_bytes=peak_bytes,
            delta_bytes=delta_bytes,
            inc_bytes_read=inc_bytes_read,
            inc_rows_written=inc_rows,
            inc_duration_s=inc_duration,
            idem_rows_written=idem_rows,
            idem_bytes_read=idem_bytes_read,
            subagent_count=sub_count,
            subagent_total_bytes=sub_bytes,
            subagent_caught_up_first=sub_first,
        ),
        stream,
        failures,
    )


def _run_antigravity_case(case: TranscriptCase, work_dir: Path) -> CaseScore:
    failures: list[str] = []
    byte_size = case.path.stat().st_size
    row_count, max_line = count_rows_and_max_line(case.path)
    session_id = "10000003-0000-4000-8000-000000000099"
    copy_path = work_dir / "transcript_full.jsonl"
    _ = shutil.copyfile(case.path, copy_path)
    if (src_ledger := inputs_path(case.path)).is_file():
        _ = shutil.copyfile(src_ledger, inputs_path(copy_path))

    tracemalloc.start()
    t0 = time.perf_counter()
    agy_record = AntigravityRecord(copy_path, session_id)
    known = KnownInputs(through=copy_path.stat().st_size)
    while not agy_record.at_end:
        _ = agy_record.read(inputs=known)
    inc_reader = IncrementalTranscriptReader()
    snapshot = inc_reader.read(copy_path)
    tracker = DescendantTranscriptTracker()
    _ = tracker.probe(session_id, copy_path, now=BASE_TIME.timestamp())
    stream = stream_into_agent_db(
        copy_path, work_dir / "agent.db", harness=Harness.ANTIGRAVITY, parser_factory=AgyEntryParser
    )
    cold_duration = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    delta_bytes = append_agy_probe_turn(
        copy_path, extract_last_agy_step(copy_path) + 1, "agy-inc-001"
    )
    inc_t0 = time.perf_counter()
    new_bound = copy_path.stat().st_size
    inc_payloads = agy_record.read(inputs=KnownInputs(through=new_bound))
    snapshot_after = inc_reader.read(copy_path)
    _ = tracker.probe(session_id, copy_path, now=BASE_TIME.timestamp())
    inc_duration = time.perf_counter() - inc_t0
    inc_rows = len(snapshot_after.rows) - len(snapshot.rows) or len(inc_payloads)
    idem_payloads = agy_record.read(inputs=KnownInputs(through=new_bound))
    snapshot_idem = inc_reader.read(copy_path)
    idem_rows = len(idem_payloads) + (len(snapshot_idem.rows) - len(snapshot_after.rows))
    if inc_rows != 2:
        failures.append(f"expected_2_appended_rows_got_{inc_rows}")
    if idem_rows != 0:
        failures.append(f"idempotent_reread_wrote_{idem_rows}")

    return build_case_score(
        CaseMeasurements(
            case_id=case.id,
            harness=case.harness,
            expected_min_turns=case.expected_min_turns,
            byte_size=byte_size,
            row_count=row_count,
            max_line=max_line,
            turn_count=stream.turns_count,
            cold_duration_s=cold_duration,
            peak_bytes=peak_bytes,
            delta_bytes=delta_bytes,
            inc_bytes_read=delta_bytes,
            inc_rows_written=inc_rows,
            inc_duration_s=inc_duration,
            idem_rows_written=idem_rows,
            idem_bytes_read=0,
            subagent_count=len(case.subagents),
            subagent_total_bytes=sum(p.stat().st_size for p in case.subagents),
            subagent_caught_up_first=None,
        ),
        stream,
        failures,
    )


def _run_codex_case(case: TranscriptCase, work_dir: Path) -> CaseScore:
    failures: list[str] = []
    byte_size = case.path.stat().st_size
    row_count, max_line = count_rows_and_max_line(case.path)
    session_id = extract_codex_session_id(case.path)
    copy_path = work_dir / f"rollout-{session_id}.jsonl"
    _ = shutil.copyfile(case.path, copy_path)
    skipped_reason: str | None = None

    tracemalloc.start()
    t0 = time.perf_counter()
    held: FollowedRecord[CodexRecordReader] | None = None
    cold_turns = 0
    if byte_size > MAX_RECOVERY_BYTES:
        skipped_reason = f"exceeds_MAX_RECOVERY_BYTES({byte_size}>{MAX_RECOVERY_BYTES})"
    else:
        held, _ = follow_counting(None, copy_path, (), lambda: CodexRecordReader(session_id, ()))
        cold_turns = len(held.reader.analysis(rows=empty_span_rows()).ledger.turns)
    stream = stream_into_agent_db(
        copy_path, work_dir / "agent.db", harness=Harness.CODEX, parser_factory=CodexEntryParser
    )
    cold_duration = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    delta_bytes = inc_rows = idem_rows = 0
    inc_bytes_read: int | None = None
    idem_bytes_read: int | None = None
    inc_duration = 0.0
    if held is not None:
        turn_id = "00000000-0000-7000-8000-ffffffff0001"
        inc_key = f"cid-{turn_id}"
        delta_bytes = append_codex_turn(copy_path, session_id, turn_id)
        inc_t0 = time.perf_counter()
        held, inc_bytes_read = follow_counting(
            held, copy_path, (inc_key,), lambda: CodexRecordReader(session_id, (inc_key,))
        )
        inc_duration = time.perf_counter() - inc_t0
        after_turns = len(held.reader.analysis(rows=empty_span_rows()).ledger.turns)
        inc_rows = max(0, after_turns - cold_turns)
        held, idem_bytes_read = follow_counting(
            held, copy_path, (inc_key,), lambda: CodexRecordReader(session_id, (inc_key,))
        )
        idem_rows = max(
            0, len(held.reader.analysis(rows=empty_span_rows()).ledger.turns) - after_turns
        )
        if inc_bytes_read > delta_bytes + _TAIL_GUARD_BYTES + _APPEND_READ_SLACK:
            failures.append(f"incremental_read_not_o_delta({inc_bytes_read}>{delta_bytes})")
        if idem_rows != 0:
            failures.append(f"idempotent_reread_wrote_{idem_rows}")

    return build_case_score(
        CaseMeasurements(
            case_id=case.id,
            harness=case.harness,
            expected_min_turns=case.expected_min_turns,
            byte_size=byte_size,
            row_count=row_count,
            max_line=max_line,
            turn_count=cold_turns if held is not None else stream.turns_count,
            cold_duration_s=cold_duration,
            peak_bytes=peak_bytes,
            delta_bytes=delta_bytes,
            inc_bytes_read=inc_bytes_read,
            inc_rows_written=inc_rows,
            inc_duration_s=inc_duration,
            idem_rows_written=idem_rows,
            idem_bytes_read=idem_bytes_read,
            subagent_count=len(case.subagents),
            subagent_total_bytes=sum(p.stat().st_size for p in case.subagents),
            subagent_caught_up_first=None,
            skipped_reason=skipped_reason,
        ),
        stream,
        failures,
    )


def run_pagination_benchmark(*, row_count: int = 5200, page_limit: int = 128) -> PaginationScore:
    """Populate a temporary ``agent.db`` with ``row_count`` rows and verify cursor pagination."""
    store = TimelineStoreV4()
    with tempfile.TemporaryDirectory(prefix="meiva-pagination-stress-") as tmp:
        conn = open_agent_db(Path(tmp) / "agent.db")
        _ = populate_timeline_v4_deep(conn, row_count=row_count)
        tracemalloc.start()
        t0 = time.perf_counter()
        back_ids: list[str] = []
        back_pages, before_seq = 0, None
        while True:
            page = store.read_page(conn, before_seq=before_seq, limit=page_limit)
            back_pages += 1
            back_ids.extend(item.item_id for item in page.items)
            if page.next_before_seq is None:
                break
            before_seq = page.next_before_seq
        fwd_ids: list[str] = []
        fwd_pages, after_seq = 0, 0
        while True:
            page = store.read_page(conn, after_seq=after_seq, limit=page_limit)
            fwd_pages += 1
            fwd_ids.extend(item.item_id for item in page.items)
            if page.next_after_seq is None:
                break
            after_seq = page.next_after_seq
        duration = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        conn.close()
    dups = (len(back_ids) - len(set(back_ids))) + (len(fwd_ids) - len(set(fwd_ids)))
    ok = (
        len(back_ids) == row_count
        and len(fwd_ids) == row_count
        and dups == 0
        and set(back_ids) == set(fwd_ids)
    )
    return PaginationScore(
        row_count=row_count,
        backward_pages=back_pages,
        forward_pages=fwd_pages,
        backward_seen=len(back_ids),
        forward_seen=len(fwd_ids),
        duplicates=dups,
        duration_s=round(duration, 4),
        peak_tracemalloc_mib=round(peak_bytes / (1024 * 1024), 2),
        ok=ok,
    )


def _run_case_score(case: TranscriptCase, work_dir: Path) -> CaseScore:
    match case.harness:
        case "claude_code":
            return _run_claude_case(case, work_dir)
        case "antigravity":
            return _run_antigravity_case(case, work_dir)
        case "codex":
            return _run_codex_case(case, work_dir)


def run_case(case: TranscriptCase) -> CaseScore:
    with tempfile.TemporaryDirectory(prefix=f"meiva-stress-{case.id}-") as tmp:
        return _run_case_score(case, Path(tmp))


def run_synthetic_suite(*, scale: Scale = "small") -> StressReport:
    """Generate synthetic giant transcripts into a temp dir and stress-test them."""
    params = scale_params(scale)
    with tempfile.TemporaryDirectory(prefix="meiva-synthetic-dataset-") as tmp:
        _ = generate_synthetic_dataset(Path(tmp), scale=scale)
        with load_dataset(Path(tmp)) as loaded:
            scores = tuple(run_case(case) for case in loaded.cases)
    return StressReport(
        mode=f"synthetic:{scale}",
        cases=scores,
        pagination=run_pagination_benchmark(row_count=params.timeline_rows),
    )


def run_dataset_suite(dataset_path: Path) -> StressReport:
    """Run every case in a directory or ``.zip`` dataset."""
    with load_dataset(dataset_path) as loaded:
        scores = tuple(run_case(case) for case in loaded.cases)
    return StressReport(
        mode="archive" if loaded.source_is_archive else "directory",
        cases=scores,
    )


@dataclass(frozen=True)
class _CliArgs:
    synthetic: bool
    dataset: Path | None
    scale: str
    format: str
    json_out: Path | None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Meiva's real transcript readers against synthetic or external datasets."
    )
    group = parser.add_mutually_exclusive_group(required=False)
    _ = group.add_argument("--synthetic", action="store_true", help="Run synthetic giant suite.")
    _ = group.add_argument("--dataset", type=Path, help="External dataset directory or .zip.")
    _ = parser.add_argument("--scale", choices=("small", "full"), default="small")
    _ = parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    _ = parser.add_argument("--json-out", type=Path, default=None)
    args = options(parser.parse_args(argv), _CliArgs)

    if args.synthetic:
        scale: Scale = "full" if args.scale == "full" else "small"
        report = run_synthetic_suite(scale=scale)
    else:
        source = resolve_dataset_source(args.dataset, environ=os.environ)
        if source is None:
            parser.error("Provide --synthetic, --dataset <path>, or set MEIVA_TRANSCRIPT_DATASET")
        report = run_dataset_suite(source)

    json_text = format_json(report)
    if args.json_out is not None:
        _ = args.json_out.write_text(json_text, encoding="utf-8")
    _ = sys.stdout.write(json_text if args.format == "json" else format_markdown(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
