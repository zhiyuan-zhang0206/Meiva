"""Pure data contracts, invariant checks, and Markdown rendering for `scale_benchmark.py`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from base.db.sqlite.schema import DEFAULT_POOL_MAX_CONNECTIONS


@dataclass(frozen=True, slots=True)
class ScaleProfile:
    name: Literal["quick", "full"]
    mesh_agents: int
    mesh_messages: int
    concurrent_steers: int
    duplicate_retries: int
    roster_sizes: tuple[int, ...]
    hidden_fraction: float = 0.95
    turn_delay_s: float = 0.004
    write_pool_max_connections: int = DEFAULT_POOL_MAX_CONNECTIONS


@dataclass(frozen=True, slots=True)
class MeshInvariants:
    messages_expected: int
    messages_in_inbox: int
    messages_projected: int
    messages_delivered: int
    message_loss: int
    duplicate_deliveries: int
    projection_gaps: int
    duplicates_missed: int


@dataclass(frozen=True, slots=True)
class LatencySummary:
    p50: float
    p95: float
    p99: float
    max: float


@dataclass(frozen=True, slots=True)
class MeshReport:
    agents: int
    write_pool_max_connections: int
    messages_unique: int
    messages_mesh: int
    concurrent_steers_sent: int
    steers_attempted: int
    steers_accepted_live: int
    duplicate_retries_sent: int
    duplicates_deduped: int
    wall_seconds: float
    throughput_msgs_per_s: float
    rss_mb: dict[str, float | None]
    peak_rss_mb: float
    rss_delta_per_msg_kib: float | None
    fd_count: dict[str, int | None]
    fd_delta_after_shutdown: int | None
    sqlite_busy_count: int
    latency_ms: LatencySummary
    invariants: MeshInvariants


@dataclass(frozen=True, slots=True)
class RosterPoint:
    total_agents: int
    visible_agents: int
    hidden_agents: int
    cold_ms: float
    warm_ms_median: float
    cold_opens: dict[str, int]
    warm_opens_5_calls: dict[str, int]
    visible_snapshot_bytes: int
    internal_snapshot_bytes: int
    bytes_per_visible_agent: float
    full_records_bytes: int
    total_records: int


@dataclass(frozen=True, slots=True)
class RosterReport:
    hidden_fraction: float
    points: tuple[RosterPoint, ...]
    ratio_max_over_min: dict[str, float]


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    mode: Literal["quick", "full"]
    platform: str
    python: str
    mesh: MeshReport
    roster: RosterReport
    failures: tuple[str, ...]


QUICK_PROFILE = ScaleProfile("quick", 20, 100, 20, 20, (20, 50, 100), turn_delay_s=0.4)
FULL_PROFILE = ScaleProfile("full", 100, 600, 100, 60, (50, 250, 1_000), turn_delay_s=0.4)


def percentile_ms(samples: Sequence[float], pct: float) -> float:
    """Linearly interpolated percentile for latency samples in milliseconds."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] * (1.0 - (rank - low)) + ordered[high] * (rank - low)


def check_ratio(numerator: float, denominator: float) -> float:
    return round(numerator / max(0.01, denominator), 2)


def check_invariants(inv: MeshInvariants) -> list[str]:
    """Return human-readable failures for any violated hard correctness invariant."""
    checks = [
        (inv.message_loss != 0, f"message_loss={inv.message_loss} (expected 0)"),
        (
            inv.duplicate_deliveries != 0,
            f"duplicate_deliveries={inv.duplicate_deliveries} (expected 0)",
        ),
        (inv.projection_gaps != 0, f"projection_gaps={inv.projection_gaps} (expected 0)"),
        (inv.duplicates_missed != 0, f"duplicates_missed={inv.duplicates_missed} (expected 0)"),
        (
            inv.messages_in_inbox != inv.messages_expected,
            f"messages_in_inbox={inv.messages_in_inbox} != expected={inv.messages_expected}",
        ),
        (
            inv.messages_projected != inv.messages_expected,
            f"messages_projected={inv.messages_projected} != expected={inv.messages_expected}",
        ),
    ]
    return [message for failed, message in checks if failed]


def check_steer_coverage(mesh: MeshReport) -> list[str]:
    """Report a run whose steers did not reach a running turn of every steered agent."""
    expected = min(mesh.agents, mesh.concurrent_steers_sent)
    if mesh.steers_accepted_live >= expected:
        return []
    return [f"steers_accepted_live={mesh.steers_accepted_live} (expected at least {expected})"]


def render_markdown(report: BenchmarkReport) -> str:
    """Render a BenchmarkReport into a Markdown summary table."""
    mesh, inv, lat, rss, fds = (
        report.mesh,
        report.mesh.invariants,
        report.mesh.latency_ms,
        report.mesh.rss_mb,
        report.mesh.fd_count,
    )
    lines = [
        f"## Meiva Scale Benchmark (`mode={report.mode}`, `{report.platform}`)",
        "",
        "### Curve A — Agent Mesh Messaging",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Agents | {mesh.agents} |",
        f"| Write pool limit (connections) | {mesh.write_pool_max_connections} |",
        (
            f"| Unique messages (incl. concurrent steers) | {mesh.messages_unique} "
            f"({mesh.concurrent_steers_sent} steers, {mesh.steers_attempted} attempted, "
            f"{mesh.steers_accepted_live} steered live) |"
        ),
        f"| Duplicate retries deduplicated | {mesh.duplicates_deduped} / {mesh.duplicate_retries_sent} |",
        f"| Throughput | {mesh.throughput_msgs_per_s} msg/s ({mesh.wall_seconds} s) |",
        f"| Latency p50 / p95 / p99 / max (ms) | {lat.p50} / {lat.p95} / {lat.p99} / {lat.max} |",
        (
            f"| RSS baseline / booted / complete / shutdown (MB) | {rss['baseline']} / "
            f"{rss['agents_booted']} / {rss['mesh_complete']} / {rss['post_shutdown']} |"
        ),
        f"| Peak RSS (MB) / delta per msg (KiB) | {mesh.peak_rss_mb} / {mesh.rss_delta_per_msg_kib} |",
        (
            f"| FD baseline / booted / complete / shutdown (delta) | {fds['baseline']} / "
            f"{fds['agents_booted']} / {fds['mesh_complete']} / {fds['post_shutdown']} "
            f"({mesh.fd_delta_after_shutdown}) |"
        ),
        f"| `SQLITE_BUSY` errors after the 5 s busy timeout | {mesh.sqlite_busy_count} |",
        (
            f"| Loss / duplicate deliveries / `projection_gap` rows | "
            f"{inv.message_loss} / {inv.duplicate_deliveries} / {inv.projection_gaps} |"
        ),
        "",
        "### Curve B — `read_roster` Scaling Slope (95% hidden workers)",
        "",
        (
            "| N | Visible | Cold (ms) | Warm med (ms) | Cold opens (host/agent/shells) | "
            "Warm opens (5 calls) | Wire roster (B) | B / visible | Internal snap (B) | Full recs (B) |"
        ),
        "| ---: | ---: | ---: | ---: | :---: | :---: | ---: | ---: | ---: | ---: |",
    ]
    for pt in report.roster.points:
        co, wo = pt.cold_opens, pt.warm_opens_5_calls
        lines.append(
            f"| {pt.total_agents} | {pt.visible_agents} | {pt.cold_ms} | {pt.warm_ms_median} | "
            f"{co['host_db']}/{co['agent_db']}/{co['shells_db']} | "
            f"{wo['host_db']}/{wo['agent_db']}/{wo['shells_db']} | "
            f"{pt.visible_snapshot_bytes} | {pt.bytes_per_visible_agent} | "
            f"{pt.internal_snapshot_bytes} | {pt.full_records_bytes} |"
        )
    r = report.roster.ratio_max_over_min
    lines.extend(
        [
            "",
            (
                f"Ratio (`max N / min N` = `{r['agents']}x`): cold `{r['cold_ms']}x`, "
                f"warm `{r['warm_ms_median']}x`, wire roster `{r['visible_snapshot_bytes']}x`, "
                f"bytes/visible `{r['bytes_per_visible_agent']}x`, "
                f"internal snap `{r['internal_snapshot_bytes']}x`, "
                f"full records `{r['full_records_bytes']}x`."
            ),
            "",
            (
                "_Note: `agent.db` schema v7 dropped `host_projection_gaps`; projection gaps are "
                "counted from `timeline_items WHERE source = 'projection_gap'`._"
            ),
        ]
    )
    if report.failures:
        lines.extend(["", "**Invariant failures:**", *[f"- {msg}" for msg in report.failures]])
    return "\n".join(lines) + "\n"
