"""Compare a test cache plan with the runner reports and attestations."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from pathlib import Path

from base.host.boundary.fields import int_field, optional_float_field, str_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.options import options
from base.host.boundary.untyped import object_of
from scripts.ci.test_cache_evidence import read_object, sha256


@dataclass(frozen=True)
class ShardReport:
    junit: Path
    validated: bool


def static_shard_reports(directory: Path, prefix: str, shards: int) -> list[ShardReport]:
    """Use the latest attempt of each shard under the active classify attempt."""
    latest: dict[int, tuple[int, ShardReport]] = {}
    for junit in directory.glob(f"*{prefix}*.xml"):
        name = junit.stem.removeprefix("failed-")
        if not name.startswith(prefix):
            continue
        attempt_text, _, shard_text = name.removeprefix(prefix).partition("-")
        attempt, shard = int(attempt_text), int(shard_text)
        if not 1 <= shard <= shards:
            raise ValueError(f"Unexpected static shard: {junit.name}")
        report = ShardReport(junit, validated=junit.stem == name)
        if shard not in latest or attempt > latest[shard][0]:
            latest[shard] = attempt, report
    return [latest[shard][1] for shard in sorted(latest)]


def junit_durations(junit: list[Path], package: Path = Path()) -> dict[str, float]:
    durations: dict[str, float] = defaultdict(float)
    for path in junit:
        for case in ET.parse(path).iter("testcase"):  # noqa: S314 - pytest's own JUnit output
            if file := case.get("file"):
                durations[(package / file.removeprefix("./")).as_posix()] += float(
                    case.attrib["time"]
                )
    return dict(durations)


def _json_object(text: str) -> dict[str, object]:
    value = object_of(json.loads, text)
    if not is_object_dict(value):
        raise ValueError("Expected a meizel JSON object")
    return value


def _failed_files(report: dict[str, object]) -> list[str]:
    failed = report["would_skip_failed"]
    if not is_object_list(failed):
        raise ValueError("Expected a list of false positives")
    return [str(file) for file in failed]


def _reason_counts(report: dict[str, object], key: str) -> dict[str, int]:
    counts = report[key]
    if not is_object_dict(counts):
        raise ValueError(f"Expected counts by {key} reason")
    return {reason: int_field(counts, reason) for reason in counts}


def _report_notes(
    report: dict[str, object], unbounded: dict[str, int], failed: list[str]
) -> list[str]:
    notes: list[str] = []
    diagnostics = report.get("diagnostics")
    if is_object_list(diagnostics) and diagnostics:
        notes.extend(["", "Diagnostics: " + ", ".join(escape(str(item)) for item in diagnostics)])
    reasons = sorted(unbounded, key=lambda reason: (-unbounded[reason], reason))
    if reasons:
        top = ", ".join(f"{escape(reason)} ({unbounded[reason]})" for reason in reasons[:5])
        notes.extend(["", f"Top unbounded reasons: {top}."])
    if failed:
        notes.extend(["", "**Skippable files that failed**", ""])
        notes.extend(f"- <code>{escape(file)}</code>" for file in failed)
    return notes


def shadow_summary(
    total: int,
    report: dict[str, object],
    reports: int,
    shards: int,
    *,
    runner: str = "pytest",
    keys: int = 0,
    strict: bool = False,
) -> str:
    skippable = int_field(report, "would_skip")
    failed = _failed_files(report)
    missing = report["would_skip_not_run"]
    if not is_object_list(missing):
        raise ValueError("Expected skippable files absent from JUnit")
    unbounded = _reason_counts(report, "unbounded")
    uncacheable = _reason_counts(report, "uncacheable")
    hit_rate = skippable / total if total else 0.0
    seconds = optional_float_field(report, "saved_seconds")
    if seconds is None:
        raise ValueError("Expected numeric saved_seconds")
    false_positives = f"**{len(failed)}**" if failed else "0"
    title = "Static pytest" if runner == "pytest" else "Frontend Vitest"
    lines = [
        f"### {title} test cache shadow mode",
        "",
        f"JUnit reports: {reports}/{shards}. Strict verification: {'passed' if strict else 'unverified'}.",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| {'Static' if runner == 'pytest' else 'Frontend'} files planned | {total} |",
        f"| Eligible keys | {keys} |",
        f"| Skippable | {skippable} ({hit_rate:.1%}) |",
        f"| False positives | {false_positives} |",
        f"| Skippable files absent from JUnit | {len(missing)} |",
        f"| Unbounded | {sum(unbounded.values())} |",
        f"| Uncacheable | {sum(uncacheable.values())} |",
        f"| Estimated testcase seconds saved | {seconds:.2f} |",
    ]
    return "\n".join(lines + _report_notes(report, unbounded, failed)) + "\n"


@dataclass(frozen=True)
class _Options:
    runner: str
    snapshot: Path
    reports: Path
    prefix: str
    shards: int
    summary: Path
    run_id: str
    outcome: str
    export_cache: Path


def _cache_command(python: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and meizel module
        [python, "-m", "meizel", "test-cache", *args],
        check=check,
        stdout=subprocess.PIPE,
        text=True,
    )


def _matches_boundary(value: object, snapshot: str, invocation: str) -> bool:
    return (
        is_object_dict(value)
        and value.get("snapshot") == snapshot
        and value.get("invocation") == invocation
        and value.get("dirty") is False
    )


def shadow_receipt(
    plan: Mapping[str, object], junit: list[Path], files: list[str], nonce: str
) -> dict[str, object] | None:
    """Bind the whole batch only when every runner observed the plan at both boundaries."""
    snapshot = str_field(plan, "snapshot")
    invocation = str_field(plan, "invocation")
    digests: list[str] = []
    dates: list[str] = []
    exit_codes: list[int] = []
    for report in junit:
        evidence = report.with_suffix(".json")
        if not evidence.is_file():
            return None
        observed = read_object(evidence)
        if not all(
            _matches_boundary(observed.get(key), snapshot, invocation)
            for key in ("before", "after")
        ):
            return None
        digest = sha256(report)
        if observed.get("report_digest") != digest:
            return None
        digests.append(digest)
        dates.append(str_field(observed, "completed_day"))
        exit_codes.append(int_field(observed, "exit_code"))
    if not dates:
        return None
    return {
        "schema": "v2",
        "plan_id": str_field(plan, "plan_id"),
        "snapshot": snapshot,
        "invocation": invocation,
        "snapshot_before": snapshot,
        "snapshot_after": snapshot,
        "read_only": False,
        "dirty_after": False,
        "mode": "shadow",
        "attempted": files,
        "nonce": nonce,
        "exit_code": next((code for code in exit_codes if code != 0), 0),
        "reports": digests,
        "completed_day": max(dates),
    }


def _report_inputs(
    opts: _Options, plan_data: dict[str, object]
) -> tuple[list[ShardReport], list[str]]:
    if opts.runner == "pytest":
        reports = static_shard_reports(opts.reports, opts.prefix, opts.shards)
        package = Path()
    else:
        path = opts.reports / "junit.xml"
        reports = [ShardReport(path, validated=True)] if path.is_file() else []
        package = Path("ui/web")
    plan = opts.snapshot / "plan.json"
    junit = [shard.junit for shard in reports]
    times = junit_durations(junit, package)
    durations = opts.snapshot / "durations.json"
    _ = durations.write_text(json.dumps(times), encoding="utf-8")
    report_args = ["--plan", str(plan), *(f"--junit={path}" for path in junit)]
    receipt = None
    if len(junit) == opts.shards:
        receipt = shadow_receipt(plan_data, junit, sorted(times), opts.run_id)
    if receipt is not None:
        receipt_path = opts.snapshot / "receipt.json"
        _ = receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        report_args.extend(["--receipt", str(receipt_path)])

    return reports, report_args


def _record_passes(opts: _Options, python: str, report_args: list[str]) -> None:
    previous = opts.snapshot / "passes.jsonl"
    if previous.is_file() and previous.stat().st_size:
        _ = _cache_command(python, "import", str(previous))
    recorded = _json_object(
        _cache_command(python, "record", *report_args, "--run", opts.run_id).stdout
    )
    count = int_field(recorded, "recorded")
    print(f"Recorded {count} {opts.runner} test file passes.")
    if count:
        _ = _cache_command(python, "prune")
        exported = _cache_command(python, "export").stdout
        if exported:
            opts.export_cache.parent.mkdir(parents=True, exist_ok=True)
            _ = opts.export_cache.write_text(exported, encoding="utf-8")


def _run_shadow(opts: _Options, python: str) -> None:
    plan = opts.snapshot / "plan.json"
    plan_data = read_object(plan)
    inventory = plan_data.get("inventory", plan_data["collected"])
    keys = plan_data["keys"]
    if not (is_object_list(inventory) and is_object_dict(keys)):
        raise ValueError("Unexpected meizel plan shape")

    reports, report_args = _report_inputs(opts, plan_data)
    durations = opts.snapshot / "durations.json"
    result = _cache_command(
        python, "report", "--strict", *report_args, "--durations", str(durations), check=False
    )
    if result.returncode not in (0, 1):
        raise ValueError(f"meizel shadow report exited {result.returncode}")
    report = _json_object(result.stdout)
    failed = _failed_files(report)
    if failed:
        print(
            f"::warning title={opts.runner} test cache false positives::"
            f"{len(failed)} skippable file(s) failed. See the job summary."
        )
    elif result.returncode:
        print(f"::warning::{opts.runner} test cache evidence did not pass strict verification.")
    with opts.summary.open("a", encoding="utf-8") as summary:
        _ = summary.write(
            shadow_summary(
                len(inventory),
                report,
                len(reports),
                opts.shards,
                runner=opts.runner,
                keys=len(keys),
                strict=result.returncode == 0,
            )
        )

    if result.returncode == 0 and opts.outcome == "success" and all(r.validated for r in reports):
        _record_passes(opts, python, report_args)


def main(argv: list[str], python: str) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--runner", choices=("pytest", "vitest"), required=True)
    _ = parser.add_argument("--snapshot", type=Path, required=True)
    _ = parser.add_argument("--reports", type=Path, required=True)
    _ = parser.add_argument("--prefix", default="")
    _ = parser.add_argument("--shards", type=int, required=True)
    _ = parser.add_argument("--summary", type=Path, required=True)
    _ = parser.add_argument("--run-id", required=True)
    _ = parser.add_argument("--outcome", required=True)
    _ = parser.add_argument("--export-cache", type=Path, required=True)
    _run_shadow(options(parser.parse_args(argv), _Options), python)


if __name__ == "__main__":
    main(sys.argv[1:], sys.executable)
