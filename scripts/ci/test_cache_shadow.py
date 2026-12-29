"""Compare the static-lane file plan with the existing CI shard reports."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from html import escape
from pathlib import Path

from base.host.boundary.fields import int_field, optional_float_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.options import options
from base.host.boundary.untyped import object_of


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


def junit_durations(junit: list[Path]) -> dict[str, float]:
    durations: dict[str, float] = defaultdict(float)
    for path in junit:
        for case in ET.parse(path).iter("testcase"):  # noqa: S314 - pytest's own JUnit output
            if file := case.get("file"):
                durations[file.removeprefix("./")] += float(case.attrib["time"])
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


def shadow_summary(total: int, report: dict[str, object], reports: int, shards: int) -> str:
    skippable = int_field(report, "would_skip")
    failed = _failed_files(report)
    missing = report["would_skip_not_run"]
    unbounded = report["unbounded"]
    uncacheable = report["uncacheable"]
    if not (is_object_list(missing) and is_object_dict(unbounded) and is_object_dict(uncacheable)):
        raise ValueError("Unexpected meizel report shape")
    reasons = sorted(unbounded, key=lambda reason: (-int_field(unbounded, reason), reason))
    top_reasons = ", ".join(f"{escape(reason)} ({unbounded[reason]})" for reason in reasons[:5])
    hit_rate = skippable / total if total else 0.0
    seconds = optional_float_field(report, "saved_seconds")
    if seconds is None:
        raise ValueError("Expected numeric saved_seconds")
    false_positives = f"**{len(failed)}**" if failed else "0"
    lines = [
        "### Static test cache shadow mode",
        "",
        f"JUnit reports: {reports}/{shards}. The plan covers the full static lane.",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Static files planned | {total} |",
        f"| Skippable | {skippable} ({hit_rate:.1%}) |",
        f"| False positives | {false_positives} |",
        f"| Skippable files absent from JUnit | {len(missing)} |",
        f"| Unbounded | {sum(int_field(unbounded, reason) for reason in unbounded)} |",
        f"| Uncacheable | {sum(int_field(uncacheable, reason) for reason in uncacheable)} |",
        f"| Estimated testcase seconds saved | {seconds:.2f} |",
    ]
    if top_reasons:
        lines.extend(["", f"Top unbounded reasons: {top_reasons}."])
    if failed:
        lines.extend(["", "**Skippable files that failed**", ""])
        lines.extend(f"- <code>{escape(file)}</code>" for file in failed)
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class _Options:
    snapshot: Path
    reports: Path
    prefix: str
    shards: int
    summary: Path
    record_run: str
    export_cache: Path


def _cache_command(python: str, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed interpreter and meizel module
        [python, "-m", "meizel", "test-cache", *args],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout


def _run_shadow(opts: _Options, python: str) -> None:
    plan = opts.snapshot / "plan.json"
    plan_data = _json_object(plan.read_text(encoding="utf-8"))
    run, skippable = plan_data["run"], plan_data["skippable"]
    if not (is_object_list(run) and is_object_list(skippable)):
        raise ValueError("Unexpected meizel plan shape")

    reports = static_shard_reports(opts.reports, opts.prefix, opts.shards)
    junit = [shard.junit for shard in reports]
    durations = opts.snapshot / "durations.json"
    _ = durations.write_text(json.dumps(junit_durations(junit)), encoding="utf-8")
    report_args = ["--plan", str(plan), *(f"--junit={path}" for path in junit)]
    report = _json_object(
        _cache_command(python, "report", *report_args, "--durations", str(durations))
    )
    failed = _failed_files(report)
    if failed:
        print(
            f"::warning title=Static test cache false positives::"
            f"{len(failed)} skippable file(s) failed. See the job summary."
        )
    with opts.summary.open("a", encoding="utf-8") as summary:
        _ = summary.write(
            shadow_summary(len(run) + len(skippable), report, len(junit), opts.shards)
        )

    # pytest-split assigns individual cases to shards. Record a file only after
    # all shards passed and all validated reports are available.
    if opts.record_run and len(reports) == opts.shards and all(r.validated for r in reports):
        previous = opts.snapshot / "passes.jsonl"
        if previous.is_file() and previous.stat().st_size:
            _ = _cache_command(python, "import", str(previous))
        recorded = _json_object(
            _cache_command(python, "record", *report_args, "--run", opts.record_run)
        )
        print(f"Recorded {int_field(recorded, 'recorded')} static test file passes.")
        _ = _cache_command(python, "prune")
        exported = _cache_command(python, "export")
        if exported:
            opts.export_cache.parent.mkdir(parents=True, exist_ok=True)
            _ = opts.export_cache.write_text(exported, encoding="utf-8")


def main(argv: list[str], python: str) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--snapshot", type=Path, required=True)
    _ = parser.add_argument("--reports", type=Path, required=True)
    _ = parser.add_argument("--prefix", required=True)
    _ = parser.add_argument("--shards", type=int, required=True)
    _ = parser.add_argument("--summary", type=Path, required=True)
    _ = parser.add_argument("--record-run", default="")
    _ = parser.add_argument("--export-cache", type=Path, required=True)
    _run_shadow(options(parser.parse_args(argv), _Options), python)


if __name__ == "__main__":
    main(sys.argv[1:], sys.executable)
