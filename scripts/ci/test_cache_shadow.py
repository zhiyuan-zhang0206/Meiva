"""Audit CI runner artifacts and publish only strictly verified cache passes."""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.fields import int_field
from base.host.boundary.json_values import is_object_list
from base.host.boundary.options import options
from scripts.ci.test_cache_evidence import cache, document, runner_boundary


def static_shard_reports(directory: Path, prefix: str, shards: int) -> dict[int, Path]:
    """Return the latest JUnit location per group, including groups that ran no files."""
    latest: dict[int, tuple[int, Path]] = {}
    for path in directory.glob(f"*{prefix}*"):
        if path.suffix != ".xml" and not path.name.endswith(".selection.json"):
            continue
        name = path.name.removesuffix(".selection.json").removesuffix(".xml")
        _, _, suffix = name.removeprefix("failed-").partition(prefix)
        attempt_text, _, group_text = suffix.partition("-")
        attempt, group = int(attempt_text), int(group_text)
        if not 1 <= group <= shards:
            raise ValueError(f"Unexpected shard group: {path.name}")
        if group not in latest or latest[group][0] < attempt:
            latest[group] = attempt, path.with_name(f"{name}.xml")
    return {group: latest[group][1] for group in sorted(latest)}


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
    export_cache: Path | None
    active: bool


def _selection(junit: Path) -> dict[str, object]:
    path = junit.with_suffix(".selection.json")
    return document(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _validate_active(plan: dict[str, object], reports: dict[int, Path], shards: int) -> None:
    files = plan.get("run")
    if not is_object_list(files) or len(reports) != shards:
        raise ValueError("Incomplete active plan or shard set")
    for group, path in reports.items():
        expected_empty = not files[group - 1 :: shards]
        selected = _selection(path)
        if selected != {"mode": "active", "plan_id": plan["plan_id"], "empty": expected_empty}:
            raise ValueError(f"Runner group {group} did not execute its selected partition")
        if path.is_file() == expected_empty:
            raise ValueError(f"Runner group {group} JUnit does not match its selected partition")


def _record(opts: _Options, python: str, evidence: list[str], export: Path) -> None:
    previous = opts.snapshot / "passes.jsonl"
    if previous.is_file() and previous.stat().st_size:
        cache(python, "import", str(previous)).check_returncode()
    result = cache(python, "record", *evidence, "--run", opts.run_id, capture=True)
    result.check_returncode()
    if int_field(document(result.stdout), "recorded") == 0:
        return
    cache(python, "prune").check_returncode()
    result = cache(python, "export", capture=True)
    result.check_returncode()
    export.parent.mkdir(parents=True, exist_ok=True)
    _ = export.write_text(result.stdout, encoding="utf-8")


def _attest_report(opts: _Options, python: str, junit: list[Path]) -> list[str] | None:
    plan_path = opts.snapshot / "plan.json"
    pairs = [
        flag
        for path in junit
        for flag in ("--evidence", str(path.with_suffix(".json")), "--junit", str(path))
    ]
    if opts.active and not junit:
        pairs.extend(runner_boundary(opts.runner, opts.snapshot / "execution.json"))
    receipt = opts.snapshot / "receipt.json"
    mode = "active" if opts.active else "shadow"
    attested = cache(
        python,
        "attest",
        "--plan",
        str(plan_path),
        *pairs,
        "--mode",
        mode,
        "--nonce",
        opts.run_id,
        "--out",
        str(receipt),
    )
    evidence = ["--plan", str(plan_path), *(f"--junit={path}" for path in junit)]
    if attested.returncode == 0:
        evidence.extend(["--receipt", str(receipt)])
    markdown = opts.snapshot / "summary.md"
    report = cache(python, "report", "--strict", *evidence, "--markdown-summary", str(markdown))
    if markdown.is_file():
        with opts.summary.open("a", encoding="utf-8") as stream:
            _ = stream.write(markdown.read_text(encoding="utf-8"))
    if attested.returncode or report.returncode:
        print(f"::warning::{opts.runner} cache evidence did not pass strict verification.")
        return None
    return evidence


def _audit(opts: _Options, python: str, reports: dict[int, Path]) -> int:
    if opts.active and opts.outcome == "success":
        if any(
            path.is_file()
            and not path.name.startswith("failed-")
            and _selection(path).get("mode") == "full"
            for path in reports.values()
        ):
            print("A native runner completed the full lane after falling back from the cache plan.")
            return 0
        plan_path = opts.snapshot / "plan.json"
        _validate_active(document(plan_path.read_text(encoding="utf-8")), reports, opts.shards)
    evidence = _attest_report(opts, python, [path for path in reports.values() if path.is_file()])
    if evidence is None:
        return int(opts.active)
    if opts.export_cache is not None and opts.outcome == "success":
        try:
            _record(opts, python, evidence, opts.export_cache)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
            print(
                f"::warning::Could not refresh verified {opts.runner} passes: {type(error).__name__}"
            )
    return 0


def main(argv: list[str], python: str) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--runner", required=True, choices=("pytest", "vitest"))
    _ = parser.add_argument("--snapshot", required=True, type=Path)
    _ = parser.add_argument("--reports", required=True, type=Path)
    _ = parser.add_argument("--prefix", default="")
    _ = parser.add_argument("--shards", required=True, type=int)
    _ = parser.add_argument("--summary", required=True, type=Path)
    _ = parser.add_argument("--run-id", required=True)
    _ = parser.add_argument("--outcome", required=True)
    _ = parser.add_argument("--export-cache", type=Path)
    _ = parser.add_argument("--active", action="store_true")
    opts = options(parser.parse_args(argv), _Options)
    reports = (
        static_shard_reports(opts.reports, opts.prefix, opts.shards)
        if opts.runner == "pytest"
        else {1: opts.reports / "junit.xml"}
    )
    return _audit(opts, python, reports)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.executable))
