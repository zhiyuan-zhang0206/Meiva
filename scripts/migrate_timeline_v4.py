#!/usr/bin/env python3
"""Fail-closed offline migrator CLI from Timeline v3 `agent.db` to flat Timeline v4.

Usage:
    .venv/bin/python scripts/migrate_timeline_v4.py --db PATH [--dry-run | --apply]
    .venv/bin/python scripts/migrate_timeline_v4.py --agents-dir PATH [--dry-run | --apply]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Literal

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from meiva_meta_harness.domain.timeline.v4_migration import (
    build_records_resolver,
    migrate_agent_db,
)
from meiva_meta_harness.domain.timeline.v4_migration_types import (
    MigrationError,
    MigrationResult,
)


def _open_sqlite(
    target: str,
    *,
    uri: bool = False,
    isolation_level: Literal["DEFERRED", "IMMEDIATE", "EXCLUSIVE"] | None = "DEFERRED",
) -> sqlite3.Connection:
    return sqlite3.connect(target, uri=uri, isolation_level=isolation_level)


class _CliArgs(argparse.Namespace):
    db: Path | None = None
    agents_dir: Path | None = None
    dry_run: bool = False
    apply: bool = False
    skip_already_v4: bool = False
    no_backup: bool = False
    records_json: Path | None = None
    audit_jsonl: Path | None = None


def _parse_args(argv: list[str] | None) -> _CliArgs:
    parser = argparse.ArgumentParser(description="Migrate Timeline v3 agent.db files to v4.")
    target = parser.add_mutually_exclusive_group(required=True)
    _ = target.add_argument("--db", type=Path, help="Path to a single agent.db file.")
    _ = target.add_argument(
        "--agents-dir", type=Path, help="Directory of <agent-uuid>/agent.db dirs."
    )
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument(
        "--dry-run", action="store_true", help="Validate on a temp copy (default)."
    )
    _ = mode.add_argument(
        "--apply", action="store_true", help="Atomically replace after validation."
    )
    _ = parser.add_argument(
        "--skip-already-v4", action="store_true", help="Verify and skip v4 DBs."
    )
    _ = parser.add_argument(
        "--no-backup", action="store_true", help="Skip creating .v3.bak on --apply."
    )
    _ = parser.add_argument(
        "--records-json", type=Path, help="Optional JSON map for NULL-body replies."
    )
    _ = parser.add_argument(
        "--audit-jsonl", type=Path, help="Write JSONL audit events to this path."
    )
    args = _CliArgs()
    _ = parser.parse_args(argv, namespace=args)
    return args


def _collect_db_paths(args: _CliArgs) -> list[Path]:
    if args.db is not None:
        return [args.db]
    if args.agents_dir is None:
        return []
    return sorted(p / "agent.db" for p in args.agents_dir.iterdir() if (p / "agent.db").is_file())


def _write_audit_jsonl(audit_jsonl: Path | None, results: list[MigrationResult]) -> None:
    if audit_jsonl is None:
        return
    audit_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with audit_jsonl.open("w", encoding="utf-8") as fh:
        for result in results:
            for event in result.audit_events:
                payload = {"event": event.event, "db_path": event.db_path, "detail": event.detail}
                _ = fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _summarize(results: list[MigrationResult]) -> dict[str, int]:
    totals = {
        "databases": len(results),
        "applied": 0,
        "dry_run_ok": 0,
        "already_v4": 0,
        "total_items": 0,
        "unavailable_publications": 0,
        "dropped_system_prompt": 0,
        "null_ordinal_steps": 0,
        "missing_received_at": 0,
        "orphan_tool_outputs": 0,
        "quotes_remapped": 0,
        "audit_events": 0,
    }
    for result in results:
        totals[result.status] += 1
        totals["total_items"] += result.counts.total_items
        totals["unavailable_publications"] += result.counts.unavailable_publications
        totals["dropped_system_prompt"] += result.counts.dropped_system_prompt
        totals["null_ordinal_steps"] += result.counts.null_ordinal_steps
        totals["missing_received_at"] += result.counts.missing_received_at
        totals["orphan_tool_outputs"] += result.counts.orphan_tool_outputs
        totals["quotes_remapped"] += result.counts.quotes_remapped
        totals["audit_events"] += len(result.audit_events)
    return totals


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    db_paths = _collect_db_paths(args)
    if not db_paths:
        print("No agent.db files found.", file=sys.stderr)
        return 1
    resolver = build_records_resolver(args.records_json)
    results = [
        migrate_agent_db(
            path,
            open_db=_open_sqlite,
            apply=args.apply,
            skip_already_v4=args.skip_already_v4,
            keep_backup=not args.no_backup,
            record_resolver=resolver,
        )
        for path in db_paths
    ]
    _write_audit_jsonl(args.audit_jsonl, results)
    print(json.dumps(_summarize(results), ensure_ascii=False))
    return 0


__all__ = ["MigrationError", "main", "migrate_agent_db"]

if __name__ == "__main__":
    raise SystemExit(main())
