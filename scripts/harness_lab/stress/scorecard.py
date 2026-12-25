"""Pure sanitized scorecard data contracts and Markdown/JSON formatters."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class CaseScore:
    """Sanitized structural & performance metrics for one transcript case."""

    id: str
    harness: str
    byte_size: int
    row_count: int
    max_line_bytes: int
    turn_count: int
    timeline_items_count: int
    projection_gap_count: int
    unread_rows_count: int
    unread_by_kind: dict[str, int]
    projector_anomaly_count: int
    projector_anomaly_by_kind: dict[str, int]
    cold_duration_s: float
    peak_tracemalloc_mib: float
    delta_bytes_appended: int
    incremental_bytes_read: int | None
    incremental_rows_written: int
    incremental_duration_s: float
    idempotent_rows_written: int
    idempotent_bytes_read: int | None
    subagent_count: int
    subagent_total_bytes: int
    subagent_caught_up_first_pass: bool | None
    ok: bool
    skipped_reader_reason: str | None = None
    failure_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PaginationScore:
    """Metrics from deep cursor pagination over ``TimelineStoreV4``."""

    row_count: int
    backward_pages: int
    forward_pages: int
    backward_seen: int
    forward_seen: int
    duplicates: int
    duration_s: float
    peak_tracemalloc_mib: float
    ok: bool


@dataclass(frozen=True, slots=True)
class StressReport:
    """Complete sanitized stress-run scorecard."""

    mode: str
    cases: tuple[CaseScore, ...]
    pagination: PaginationScore | None = None

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.cases) and (self.pagination is None or self.pagination.ok)


@dataclass(frozen=True, slots=True)
class StreamSummary:
    """Aggregated counts produced while streaming a transcript into ``agent.db``."""

    turns_count: int
    items_count: int
    gaps_count: int
    unread_by_kind: dict[str, int]
    projector_by_kind: dict[str, int]


@dataclass(frozen=True, slots=True)
class CaseMeasurements:
    """Raw measurements collected while replaying one transcript case."""

    case_id: str
    harness: str
    expected_min_turns: int | None
    byte_size: int
    row_count: int
    max_line: int
    turn_count: int
    cold_duration_s: float
    peak_bytes: int
    delta_bytes: int
    inc_bytes_read: int | None
    inc_rows_written: int
    inc_duration_s: float
    idem_rows_written: int
    idem_bytes_read: int | None
    subagent_count: int
    subagent_total_bytes: int
    subagent_caught_up_first: bool | None
    skipped_reason: str | None = None


def build_case_score(
    measured: CaseMeasurements,
    stream: StreamSummary,
    failures: Sequence[str] = (),
) -> CaseScore:
    """Validate structural invariants and assemble a ``CaseScore``."""
    reasons = list(failures)
    if stream.gaps_count != 0:
        reasons.append(f"projection_gap={stream.gaps_count}")
    if (
        measured.expected_min_turns is not None
        and measured.turn_count < measured.expected_min_turns
    ):
        reasons.append(f"turns_below_min({measured.turn_count}<{measured.expected_min_turns})")
    return CaseScore(
        id=measured.case_id,
        harness=measured.harness,
        byte_size=measured.byte_size,
        row_count=measured.row_count,
        max_line_bytes=measured.max_line,
        turn_count=measured.turn_count,
        timeline_items_count=stream.items_count,
        projection_gap_count=stream.gaps_count,
        unread_rows_count=sum(stream.unread_by_kind.values()),
        unread_by_kind=stream.unread_by_kind,
        projector_anomaly_count=sum(stream.projector_by_kind.values()),
        projector_anomaly_by_kind=stream.projector_by_kind,
        cold_duration_s=round(measured.cold_duration_s, 4),
        peak_tracemalloc_mib=round(measured.peak_bytes / (1024 * 1024), 2),
        delta_bytes_appended=measured.delta_bytes,
        incremental_bytes_read=measured.inc_bytes_read,
        incremental_rows_written=measured.inc_rows_written,
        incremental_duration_s=round(measured.inc_duration_s, 4),
        idempotent_rows_written=measured.idem_rows_written,
        idempotent_bytes_read=measured.idem_bytes_read,
        subagent_count=measured.subagent_count,
        subagent_total_bytes=measured.subagent_total_bytes,
        subagent_caught_up_first_pass=measured.subagent_caught_up_first,
        ok=not reasons,
        skipped_reader_reason=measured.skipped_reason,
        failure_reasons=tuple(reasons),
    )


def format_markdown(report: StressReport) -> str:
    """Format a sanitized Markdown scorecard (never includes transcript text)."""
    lines = [
        f"## Transcript Stress Report (`{report.mode}`)",
        "",
        "| Case | Harness | Size (MiB) | Rows | MaxLine (MiB) | Turns | Items | Gaps | Unread | Cold (s) | Peak (MiB) | Inc Read / Δ | Idem | OK |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for c in report.cases:
        inc = (
            f"{c.incremental_bytes_read}/{c.delta_bytes_appended}"
            if c.incremental_bytes_read is not None
            else "n/a"
        )
        status = "PASS" if c.ok else f"FAIL ({','.join(c.failure_reasons)})"
        lines.append(
            f"| `{c.id}` | `{c.harness}` | {c.byte_size / (1024 * 1024):.2f} | {c.row_count} "
            f"| {c.max_line_bytes / (1024 * 1024):.2f} | {c.turn_count} "
            f"| {c.timeline_items_count} | {c.projection_gap_count} | {c.unread_rows_count} "
            f"| {c.cold_duration_s:.3f} | {c.peak_tracemalloc_mib:.2f} | {inc} "
            f"| {c.idempotent_rows_written} | {status} |"
        )
        if c.unread_by_kind:
            lines.append(f"  - unread kinds for `{c.id}`: `{c.unread_by_kind}`")
        if c.projector_anomaly_by_kind:
            lines.append(f"  - projector anomalies for `{c.id}`: `{c.projector_anomaly_by_kind}`")
        if c.skipped_reader_reason:
            lines.append(f"  - reader note for `{c.id}`: `{c.skipped_reader_reason}`")
        if c.subagent_count:
            lines.append(
                f"  - subagents for `{c.id}`: count={c.subagent_count}, "
                f"bytes={c.subagent_total_bytes / (1024 * 1024):.2f} MiB, "
                f"caught_up_first_pass={c.subagent_caught_up_first_pass}"
            )
    if report.pagination is not None:
        p = report.pagination
        lines.extend(
            [
                "",
                f"- `timeline_v4_deep_pagination`: rows={p.row_count}, "
                f"back_pages={p.backward_pages}, fwd_pages={p.forward_pages}, "
                f"dups={p.duplicates}, duration={p.duration_s:.3f}s, "
                f"peak={p.peak_tracemalloc_mib:.2f} MiB, ok={p.ok}",
            ]
        )
    return "\n".join(lines) + "\n"


def format_json(report: StressReport) -> str:
    """Format a sanitized JSON scorecard."""
    payload = {
        "mode": report.mode,
        "ok": report.ok,
        "cases": [asdict(case) for case in report.cases],
        "pagination": asdict(report.pagination) if report.pagination is not None else None,
    }
    return json.dumps(payload, indent=2) + "\n"
