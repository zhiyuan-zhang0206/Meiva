"""Export GitHub Actions run observability as re-emitted OTLP gauges.

Read-only GitHub queries republish 30 cluster-time days as absolute gauges.
Warm caches replay 48 hours; cold cursors cap at ten 100-run pages. Failed reads
abort before cache writes or emission. White-run share deduplicates instant
skip, superseded and abandoned in order; v1 excludes signatures/job timing.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# meiva:note
# The script-mode root guard must run before importing the checkout-owned API.
from base.clock import Timers  # noqa: E402
from base.host.boundary.fields import optional_int_field, optional_str_field  # noqa: E402
from base.host.boundary.json_values import is_object_dict  # noqa: E402
from base.host.boundary.options import options  # noqa: E402
from base.host.boundary.untyped import object_of  # noqa: E402
from base.telemetry import EventPipeline  # noqa: E402
from scripts.ci.pull_requests import runs_api  # noqa: E402
from scripts.ci.pull_requests.gh_process import GhProcess  # noqa: E402
from scripts.ci.pull_requests.runs_api import PullRecord, RunRecord  # noqa: E402
from scripts.ci.pull_requests.runs_contracts import (  # noqa: E402
    Metrics,
    RunCache,
    Snapshot,
    SnapshotRepository,
    SnapshotRun,
    SnapshotWindow,
)

DEFAULT_REPO = "zhiyuan-zhang0206/Meiva"
# Thirty days matches PR flow and lets the next sampler republish a day after
# Prometheus's shorter retention horizon would otherwise have expired it.
DEFAULT_WINDOW_DAYS = 30
PROCESS_NAME = "ci-runs-export"

_STATE_DIR_RELATIVE = Path("state") / "ci-runs"
# Ten pages bounds each created-at cursor segment; the next cursor continues
# older data instead of silently shrinking a busy repository's observation.
_MAX_RUN_PAGES_PER_CURSOR = 10
# Closed PRs are smaller but the larger cap makes an unexpectedly busy window
# fail loudly instead of emitting an incomplete authoritative population.
_MAX_CLOSED_PR_PAGES = 80
# A run can still receive a conclusion/attempt update after creation; replay
# two days on every warm pass so those late changes replace the cached record.
_INCREMENTAL_OVERLAP = timedelta(hours=48)
# Keep a small pre-window margin because a PR can close shortly after a run
# created near the window boundary; it also makes repeated daily pruning safe.
_CACHE_MARGIN = timedelta(days=2)

_ZOMBIE_SECONDS = 6 * 60 * 60  # GitHub wall time after runner death is an artifact.
_INSTANT_SKIP_SECONDS = 2  # zero-execution proof/watchdog wrapper signature.
_SUPERSEDE_SECONDS = 300  # replacement run must follow the cancellation promptly.
_TRUNK_MERGE_BRANCH = re.compile(r"^trunk-merge/pr-(\d+)(?:/|$)")
_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
# Rerun-recovery/machinery wrappers: Meiva's CI failed-job rerun and exampleapp's
# Runner shutdown rerun must remain visible as separately filterable noise.
_WATCHDOG_WORKFLOW_NAMES = frozenset({"CI failed-job rerun", "Runner shutdown rerun"})


@dataclass(frozen=True)
class Options:
    # meiva:note
    # The flags `main` reads, as the parser answered them.

    repo: list[str] | None
    window_days: int
    state_dir: Path | None
    dry_run: bool
    print_snapshot: bool


@dataclass
class RepoCollection:
    """One repository's computed state, retained until every repo succeeds."""

    repo: str
    cache: RunCache
    daily: dict[str, Metrics]
    workflows: dict[str, Metrics]
    window_runs: int
    window_prs: int
    api_requests: int


def cluster_tz() -> ZoneInfo:
    """Return the configured cluster clock used for every date label."""
    from base.clock import Clock

    return Clock.from_settings().explicit_zone()


def complete_days(now: datetime, days: int, tz: ZoneInfo) -> list[date]:
    """Return the requested complete cluster-time days, oldest first."""
    last_complete = now.astimezone(tz).date() - timedelta(days=1)
    return [last_complete - timedelta(days=index) for index in range(days - 1, -1, -1)]


def _run_id(run: RunRecord) -> int:
    identifier = optional_int_field(run, "id")
    if identifier is None:
        raise runs_api.CiRunsError("workflow run lacks an integer id")
    return identifier


def _pr_number(pr: PullRecord) -> int:
    number = optional_int_field(pr, "number")
    if number is None:
        raise runs_api.CiRunsError("pull request lacks an integer number")
    return number


def _attempt(run: RunRecord) -> int:
    return optional_int_field(run, "run_attempt") or 0


def wall_seconds(run: RunRecord) -> float | None:
    """Return observed wall time from start (or creation) to latest update."""
    started = runs_api.parse_timestamp(run.get("run_started_at")) or runs_api.parse_timestamp(
        run.get("created_at")
    )
    updated = runs_api.parse_timestamp(run.get("updated_at"))
    if started is None or updated is None:
        return None
    return max(0.0, (updated - started).total_seconds())


def is_zombie(run: RunRecord) -> bool:
    """A six-hour wall clock is a runner-death artifact, not execution time."""
    wall = wall_seconds(run)
    return wall is not None and wall > _ZOMBIE_SECONDS


def is_instant_skip(run: RunRecord) -> bool:
    """Skipped wrappers that executed no useful work."""
    wall = wall_seconds(run)
    return run.get("conclusion") == "skipped" and wall is not None and wall <= _INSTANT_SKIP_SECONDS


def is_failed(run: RunRecord) -> bool:
    """Whether GitHub gave this run one of the CI-red conclusions."""
    return run.get("conclusion") in _FAILED_CONCLUSIONS


def workflow_class(name: object) -> str:
    """Map the conservative reviewed workflow-name rules to one noise class."""
    label = str(name or "")
    lowered = label.lower()
    if label in _WATCHDOG_WORKFLOW_NAMES:
        return "watchdog"
    if "proof" in lowered or "evidence" in lowered or lowered.endswith(("contracts", "contract")):
        return "proof"
    if label.startswith("Release"):
        return "release"
    return "core"


def superseded_ids(runs: Iterable[RunRecord]) -> set[int]:
    """Cancelled runs promptly replaced on the same workflow/branch pair."""
    grouped: dict[tuple[object, object], list[RunRecord]] = defaultdict(list)
    for run in runs:
        grouped[(run.get("workflow_id"), run.get("head_branch"))].append(run)
    result: set[int] = set()
    for siblings in grouped.values():
        siblings.sort(
            key=lambda run: (
                runs_api.parse_timestamp(run.get("created_at")) or datetime.min.replace(tzinfo=UTC)
            )
        )
        for index, run in enumerate(siblings):
            if run.get("conclusion") != "cancelled":
                continue
            cancelled_created = runs_api.parse_timestamp(run.get("created_at"))
            updated = runs_api.parse_timestamp(run.get("updated_at"))
            if cancelled_created is None or updated is None:
                continue
            for newer in siblings[index + 1 :]:
                created = runs_api.parse_timestamp(newer.get("created_at"))
                if created is None or created <= cancelled_created:
                    continue
                delay = (created - updated).total_seconds()
                if delay > _SUPERSEDE_SECONDS:
                    break
                if abs(delay) <= _SUPERSEDE_SECONDS:
                    result.add(_run_id(run))
                    break
    return result


def trunk_merge_pr_number(branch: object) -> int | None:
    """Resolve Trunk's synthetic branch to its real PR number."""
    match = _TRUNK_MERGE_BRANCH.match(str(branch or ""))
    return int(match[1]) if match else None


# meiva:note
# The object entries of a cached id-keyed table; anything else is dropped.
def _records(value: object) -> dict[str, dict[str, object]]:
    if not is_object_dict(value):
        return {}
    return {key: record for key, record in value.items() if is_object_dict(record)}


def load_cache(path: Path) -> RunCache:
    """Load one repository cache; absent or corrupt cache heals via a cold walk."""
    cold = RunCache(runs={}, prs={}, last_fetch_end=None)
    try:
        cached = object_of(json.loads, path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return cold
    if not is_object_dict(cached):
        return cold
    return RunCache(
        runs=_records(cached.get("runs")),
        prs=_records(cached.get("prs")),
        last_fetch_end=optional_str_field(cached, "last_fetch_end"),
    )


def _completed_at(pr: PullRecord) -> datetime | None:
    return runs_api.parse_timestamp(pr.get("merged_at")) or runs_api.parse_timestamp(
        pr.get("closed_at")
    )


def merge_cache(
    cache: RunCache,
    fresh_runs: Iterable[RunRecord],
    fresh_prs: Iterable[PullRecord],
    *,
    cache_start: datetime,
    fetched_end: datetime,
) -> RunCache:
    """Merge updated API records by stable id and prune only old cache state."""
    runs = dict(cache["runs"])
    prs = dict(cache["prs"])
    for run in fresh_runs:
        runs[str(_run_id(run))] = run
    for pr in fresh_prs:
        prs[str(_pr_number(pr))] = pr
    runs = {
        key: run
        for key, run in runs.items()
        if (created := runs_api.parse_timestamp(run.get("created_at"))) is not None
        and created >= cache_start
    }
    prs = {
        key: pr
        for key, pr in prs.items()
        if (completed := _completed_at(pr)) is not None and completed >= cache_start
    }
    return RunCache(
        version=1,
        last_fetch_end=fetched_end.astimezone(UTC).isoformat(),
        runs=runs,
        prs=prs,
    )


def _cache_path(state_dir: Path, repo: str) -> Path:
    """A readable repo-derived cache filename without path separators."""
    return state_dir / f"{repo.replace('/', '--')}.json"


def save_json(path: Path, payload: RunCache | Snapshot) -> None:
    """Atomically persist cache/snapshot state so crashes preserve the prior file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    try:
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def _runs_in_days(runs: Iterable[RunRecord], days: set[date], tz: ZoneInfo) -> list[RunRecord]:
    result: list[RunRecord] = []
    for run in runs:
        created = runs_api.parse_timestamp(run.get("created_at"))
        if created is not None and created.astimezone(tz).date() in days:
            result.append(run)
    return result


def _candidate_prs(
    run: RunRecord,
    by_number: dict[int, PullRecord],
    by_branch: dict[str, list[PullRecord]],
) -> list[PullRecord]:
    """The PRs a run may belong to: the trunk-merge synthetic branch's real PR, else its branch's."""
    branch = run.get("head_branch")
    synthetic = trunk_merge_pr_number(branch)
    if synthetic is not None and synthetic in by_number:
        return [by_number[synthetic]]
    if isinstance(branch, str):
        return by_branch[branch]
    return []


def _attributed_pr(candidates: list[PullRecord], created: datetime) -> PullRecord | None:
    """The latest-opened candidate whose branch life (with slack) contains the run's creation."""
    valid = [
        (opened, pr)
        for pr in candidates
        if (opened := runs_api.parse_timestamp(pr.get("created_at"))) is not None
        and (completed := _completed_at(pr)) is not None
        and opened - timedelta(hours=2) <= created <= completed + timedelta(hours=1)
    ]
    return max(valid, key=lambda pair: pair[0])[1] if valid else None


def attribute_runs(runs: Iterable[RunRecord], prs: Iterable[PullRecord]) -> dict[int, int]:
    """Return one best closed-PR attribution per run id, based on branch life."""
    by_number: dict[int, PullRecord] = {}
    by_branch: dict[str, list[PullRecord]] = defaultdict(list)
    for pr in prs:
        number = pr.get("number")
        branch = pr.get("head_ref")
        if not isinstance(number, int) or not isinstance(branch, str) or _completed_at(pr) is None:
            continue
        by_number[number] = pr
        by_branch[branch].append(pr)
    attributed: dict[int, int] = {}
    for run in runs:
        identifier = run.get("id")
        created = runs_api.parse_timestamp(run.get("created_at"))
        if not isinstance(identifier, int) or created is None:
            continue
        selected = _attributed_pr(_candidate_prs(run, by_number, by_branch), created)
        if selected is not None:
            attributed[identifier] = _pr_number(selected)
    return attributed


def percentile(values: Iterable[float], quantile: float) -> float | None:
    """Linear interpolation between closest ranks, matching PR-flow percentiles."""
    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return round(ordered[0], 1)
    position = quantile * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 1)


def _flags(run: RunRecord, superseded: set[int], abandoned_shas: set[str]) -> dict[str, bool]:
    identifier = _run_id(run)
    head_sha = optional_str_field(run, "head_sha")
    label = workflow_class(run.get("name"))
    wall = wall_seconds(run)
    return {
        "zombie": is_zombie(run),
        "instant_skip": is_instant_skip(run),
        "superseded": identifier in superseded,
        "superseded_zero": identifier in superseded
        and wall is not None
        and wall <= _INSTANT_SKIP_SECONDS,
        "failed": is_failed(run),
        "retried_failed": is_failed(run) and _attempt(run) >= 2,
        "self_healed": _attempt(run) >= 2 and run.get("conclusion") == "success",
        "abandoned": head_sha is not None and head_sha in abandoned_shas,
        "watchdog": label == "watchdog",
        "proof": label == "proof",
    }


def _abandoned_shas(prs: list[PullRecord]) -> set[str]:
    return {
        sha
        for pr in prs
        if pr.get("merged_at") is None and (sha := optional_str_field(pr, "head_sha")) is not None
    }


_DAY_FLAG_COUNTS = (
    "instant_skip",
    "watchdog",
    "proof",
    "superseded",
    "superseded_zero",
    "failed",
    "retried_failed",
    "self_healed",
    "abandoned",
    "zombie",
)


def _day_counts(
    group: list[RunRecord], flags: dict[int, dict[str, bool]], prs_completed: int
) -> Metrics:
    counts: Metrics = {
        f"{name}_runs": sum(value[name] for value in flags.values()) for name in _DAY_FLAG_COUNTS
    }
    counts["runs"] = len(group)
    counts["cancelled_runs"] = sum(run.get("conclusion") == "cancelled" for run in group)
    counts["prs_completed"] = prs_completed
    return counts


def _day_shares(group: list[RunRecord], flags: dict[int, dict[str, bool]]) -> dict[str, float]:
    white = sum(
        value["instant_skip"] or value["superseded"] or value["abandoned"]
        for value in flags.values()
    )
    retried = sum(_attempt(run) >= 2 for run in group)
    noise = sum(value["watchdog"] or value["proof"] for value in flags.values())
    return {
        "white_run_share": round(white / len(group), 3),
        "retry_share": round(retried / len(group), 3),
        "noise_run_share": round(noise / len(group), 3),
    }


def _pr_figures(
    pr_runs: list[RunRecord], superseded: set[int], abandoned_shas: set[str]
) -> tuple[float, int, bool]:
    """One PR's wall minutes, executed-run count, and whether it passed first time."""
    flagged = [(run, _flags(run, superseded, abandoned_shas)) for run in pr_runs]
    ran = [
        (run, f) for run, f in flagged if not (f["zombie"] or f["instant_skip"] or f["watchdog"])
    ]
    duration = sum((wall_seconds(run) or 0) / 60 for run, _ in ran)
    executed = [run for run, f in ran if not f["proof"]]
    first_pass = not any(is_failed(run) or _attempt(run) >= 2 for run in executed)
    return duration, len(executed), first_pass


def _per_pr_stats(
    per_pr: dict[int, list[RunRecord]], superseded: set[int], abandoned_shas: set[str]
) -> dict[str, float | None]:
    """Duration, run-count and first-pass statistics over one day's completed PRs."""
    figures = [_pr_figures(pr_runs, superseded, abandoned_shas) for pr_runs in per_pr.values()]
    durations = [duration for duration, _, _ in figures]
    run_counts = [float(len(pr_runs)) for pr_runs in per_pr.values()]
    executed = [float(count) for _, count, _ in figures]
    return {
        "per_pr_duration_median_minutes": percentile(durations, 0.5),
        "per_pr_duration_p90_minutes": percentile(durations, 0.9),
        "per_pr_runs_median": percentile(run_counts, 0.5),
        "per_pr_runs_p90": percentile(run_counts, 0.9),
        "per_pr_runs_executed_median": percentile(executed, 0.5),
        "first_pass_pr_share": round(sum(first for _, _, first in figures) / len(per_pr), 3),
    }


def _by_day[Record: dict[str, object]](
    items: list[Record],
    stamp: Callable[[Record], datetime | None],
    days: list[date],
    tz: ZoneInfo,
) -> dict[date, list[Record]]:
    grouped: dict[date, list[Record]] = {day: [] for day in days}
    for item in items:
        moment = stamp(item)
        if moment is not None and (day := moment.astimezone(tz).date()) in grouped:
            grouped[day].append(item)
    return grouped


def _runs_per_completed_pr(
    completed_prs: list[PullRecord],
    run_pr: dict[int, int],
    runs_by_id: dict[int, RunRecord],
) -> dict[int, list[RunRecord]]:
    numbers = {
        number for pr in completed_prs if (number := optional_int_field(pr, "number")) is not None
    }
    per_pr: dict[int, list[RunRecord]] = defaultdict(list)
    for identifier, number in run_pr.items():
        if number in numbers and identifier in runs_by_id:
            per_pr[number].append(runs_by_id[identifier])
    return per_pr


def daily_aggregates(
    runs: list[RunRecord],
    prs: list[PullRecord],
    days: list[date],
    tz: ZoneInfo,
) -> dict[str, Metrics]:
    """Compute day-labelled count, share, and per-completed-PR absolute state."""
    by_day = _by_day(runs, lambda run: runs_api.parse_timestamp(run.get("created_at")), days, tz)
    prs_by_day = _by_day(prs, _completed_at, days, tz)
    abandoned_shas = _abandoned_shas(prs)
    superseded = superseded_ids(runs)
    run_pr = attribute_runs(runs, prs)
    runs_by_id = {_run_id(run): run for run in runs}
    result: dict[str, Metrics] = {}
    for day in days:
        group = by_day[day]
        flags = {_run_id(run): _flags(run, superseded, abandoned_shas) for run in group}
        entry = _day_counts(group, flags, len(prs_by_day[day]))
        if group:
            entry.update(_day_shares(group, flags))
        per_pr = _runs_per_completed_pr(prs_by_day[day], run_pr, runs_by_id)
        entry["prs_with_runs"] = len(per_pr)
        if per_pr:
            for key, figure in _per_pr_stats(per_pr, superseded, abandoned_shas).items():
                if figure is not None:
                    entry[key] = figure
        result[day.isoformat()] = entry
    return result


def workflow_aggregates(runs: list[RunRecord], prs: list[PullRecord]) -> dict[str, Metrics]:
    """Compute trailing-window workflow fragility stats and execution percentiles."""
    abandoned_shas = _abandoned_shas(prs)
    superseded = superseded_ids(runs)
    run_pr = attribute_runs(runs, prs)
    completed_with_runs = set(run_pr.values())
    grouped: dict[str, list[RunRecord]] = defaultdict(list)
    for run in runs:
        grouped[str(run.get("name") or "unnamed workflow")].append(run)
    result: dict[str, Metrics] = {}
    for workflow, group in grouped.items():
        flags = [_flags(run, superseded, abandoned_shas) for run in group]
        appeared = {run_pr[_run_id(run)] for run in group if _run_id(run) in run_pr}
        result[workflow] = _workflow_entry(group, flags, appeared, completed_with_runs)
    return result


_WORKFLOW_FLAG_COUNTS = ("failed", "self_healed", "retried_failed", "superseded", "instant_skip")


def _workflow_entry(
    group: list[RunRecord],
    flags: list[dict[str, bool]],
    appeared: set[int],
    completed_with_runs: set[int],
) -> Metrics:
    entry: Metrics = {
        f"{name}_runs": sum(value[name] for value in flags) for name in _WORKFLOW_FLAG_COUNTS
    }
    entry["runs"] = len(group)
    entry["cancelled_runs"] = sum(run.get("conclusion") == "cancelled" for run in group)
    entry["prs_appeared_on"] = len(appeared)
    if completed_with_runs:
        entry["pr_appearance_share"] = round(len(appeared) / len(completed_with_runs), 3)
    if group:
        retried = sum(_attempt(run) >= 2 for run in group)
        entry["retry_share"] = round(retried / len(group), 3)
    execution = [
        wall
        for run in group
        if not is_zombie(run)
        if (wall := wall_seconds(run)) is not None and wall > _INSTANT_SKIP_SECONDS
    ]
    median = percentile(execution, 0.5)
    p90 = percentile(execution, 0.9)
    if median is not None and p90 is not None:
        entry["exec_median_seconds"] = median
        entry["exec_p90_seconds"] = p90
    return entry


def collect_repo(
    repo: str,
    days: list[date],
    now: datetime,
    tz: ZoneInfo,
    state_dir: Path,
    *,
    run_process: GhProcess,
    timers: Timers,
) -> RepoCollection:
    """Fetch, merge, and recompute one repo without persisting partial state."""
    window_start = datetime.combine(days[0], day_time.min, tzinfo=tz).astimezone(UTC)
    cache_start = window_start - _CACHE_MARGIN
    cache = load_cache(_cache_path(state_dir, repo))
    watermark = runs_api.parse_timestamp(cache["last_fetch_end"])
    fetch_start = (
        cache_start if watermark is None else max(cache_start, watermark - _INCREMENTAL_OVERLAP)
    )
    stats = runs_api.FetchStats()
    fresh_runs = runs_api.fetch_runs(
        repo,
        fetch_start,
        now,
        stats,
        run_process=run_process,
        timers=timers,
        max_pages=_MAX_RUN_PAGES_PER_CURSOR,
    )
    fresh_prs = runs_api.fetch_closed_prs(
        repo,
        fetch_start,
        stats,
        run_process=run_process,
        timers=timers,
        max_pages=_MAX_CLOSED_PR_PAGES,
    )
    merged = merge_cache(
        cache,
        fresh_runs,
        fresh_prs,
        cache_start=cache_start,
        fetched_end=now,
    )
    runs = _runs_in_days(merged["runs"].values(), set(days), tz)
    prs = list(merged["prs"].values())
    attribution = attribute_runs(runs, prs)
    return RepoCollection(
        repo=repo,
        cache=merged,
        daily=daily_aggregates(runs, prs, days, tz),
        workflows=workflow_aggregates(runs, prs),
        window_runs=len(runs),
        window_prs=len(set(attribution.values())),
        api_requests=stats.api_requests,
    )


def build_snapshot(
    collections: Iterable[RepoCollection], days: list[date], now: datetime, tz: ZoneInfo
) -> Snapshot:
    """Build the reconciliation JSON used by dry-run and persistent snapshots."""
    return Snapshot(
        version=1,
        generated_at=now.astimezone(UTC).isoformat(),
        window=SnapshotWindow(
            days=len(days),
            start_day=days[0].isoformat(),
            end_day=days[-1].isoformat(),
            timezone=str(tz),
        ),
        repositories={
            item.repo: SnapshotRepository(
                days=item.daily,
                workflows=item.workflows,
                run=SnapshotRun(
                    window_days=len(days),
                    window_runs=item.window_runs,
                    window_prs=item.window_prs,
                    api_requests=item.api_requests,
                ),
            )
            for item in collections
        },
    )


def emit_snapshot(snapshot: Snapshot, *, pipeline: EventPipeline, home: Path) -> None:
    """Emit absolute states after all repositories succeed, using the exporter
    process dimension for both standalone and scheduled invocation."""
    from base import telemetry

    telemetry.init_telemetry(home=home, process=PROCESS_NAME, pipeline=pipeline)
    pipeline.warmup_exports()
    for repo, payload in snapshot["repositories"].items():
        for day, fields in sorted(payload["days"].items()):
            telemetry.emit(
                "telemetry", "ci_runs_daily", attributes={"repo": repo, "day": day, **fields}
            )
        for workflow, fields in sorted(payload["workflows"].items()):
            telemetry.emit(
                "telemetry",
                "ci_workflow_window",
                attributes={"repo": repo, "workflow": workflow, **fields},
            )
        telemetry.emit("telemetry", "ci_runs_run", attributes={"repo": repo, **payload["run"]})
    telemetry.sync()


def _parse_args(argv: list[str] | None) -> Options:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--repo", action="append", default=None, help="owner/name to sample (repeatable)"
    )
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    parser.add_argument(
        "--state-dir", type=Path, default=None, help="override $MEIVA_HOME/state/ci-runs"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print JSON without writes or emission"
    )
    parser.add_argument("--print-snapshot", action="store_true", help="print reconciliation JSON")
    parsed = options(parser.parse_args(argv), Options)
    # Three default windows cap a cold walk's request budget while preserving
    # enough history for reconciliation beyond Prometheus's retention.
    if parsed.window_days < 1 or parsed.window_days > 90:
        parser.error("--window-days must be between 1 and 90")
    repos = parsed.repo or [DEFAULT_REPO]
    if len(set(repos)) != len(repos):
        parser.error("--repo values must be unique")
    return parsed


def main(
    argv: list[str],
    *,
    run_process: GhProcess,
    timers: Timers,
    home: Path,
    producer: Callable[[], EventPipeline] | None = None,
) -> int:
    """Run the sampler, returning one on authoritative fetch failure."""
    args = _parse_args(argv)
    repos = args.repo or [DEFAULT_REPO]
    image = None
    if not args.dry_run and producer is None:
        from base.native_process.loaded_commit import LoadedCommit

        image = LoadedCommit.capture(_REPO_ROOT)
    tz = cluster_tz()
    now = datetime.now(UTC)
    days = complete_days(now, args.window_days, tz)
    state_dir = home / _STATE_DIR_RELATIVE if args.state_dir is None else args.state_dir
    try:
        collections = [
            collect_repo(repo, days, now, tz, state_dir, run_process=run_process, timers=timers)
            for repo in repos
        ]
    except runs_api.CiRunsError as exc:
        print(f"ci-runs-export: {exc}", file=sys.stderr)
        return 1
    snapshot = build_snapshot(collections, days, now, tz)
    if not args.dry_run:
        for item in collections:
            save_json(_cache_path(state_dir, item.repo), item.cache)
        save_json(state_dir / "snapshot.json", snapshot)
        from scripts.ci.pull_requests.export_process import owned_event_pipeline

        lifetime = (
            nullcontext(producer())
            if producer is not None
            else owned_event_pipeline(PROCESS_NAME, image=image, home=home)
        )
        with lifetime as pipeline:
            emit_snapshot(snapshot, pipeline=pipeline, home=home)
    if args.dry_run or args.print_snapshot:
        print(json.dumps(snapshot, indent=1, sort_keys=True))
    else:
        print(
            f"ci-runs-export: {snapshot['window']['start_day']}..{snapshot['window']['end_day']} — "
            f"{sum(item.window_runs for item in collections)} runs, emitted"
        )
    return 0


if __name__ == "__main__":
    from base.clock import SYSTEM_TIMERS
    from base.paths import meiva_home

    sys.exit(
        main(sys.argv[1:], run_process=subprocess.run, timers=SYSTEM_TIMERS, home=meiva_home())
    )
