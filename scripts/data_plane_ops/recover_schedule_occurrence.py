#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from services.wake.schedule_manager.operator_recover import (
    ScheduleRecoveryError,
    recover_schedule_occurrences,
)


class _Arguments(argparse.Namespace):
    db: Path
    schedule_ids: list[int] | None
    all_unknown: bool
    dry_run: bool
    force_failed: bool
    now: str | None


def _parse_now(raw: str | None) -> datetime:
    if raw is None:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--now must include an explicit timezone offset")
    return parsed


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Verify process custody and settle stuck owner-local schedule occurrences."
    )
    _ = parser.add_argument(
        "--db",
        type=Path,
        required=True,
        help="Path to host.db (machine schedules) or state/agents/<uuid>/agent.db.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    _ = target.add_argument(
        "--schedule-id",
        type=int,
        action="append",
        dest="schedule_ids",
        help="Schedule ID to inspect and recover (repeatable).",
    )
    _ = target.add_argument(
        "--all-unknown",
        action="store_true",
        help="Recover all schedules with execution_unknown occurrences.",
    )
    _ = parser.add_argument("--dry-run", action="store_true", help="Plan without mutating DB.")
    _ = parser.add_argument(
        "--force-failed",
        action="store_true",
        help="Allow settling timed-out or dead mid-payload runs as failed.",
    )
    _ = parser.add_argument(
        "--now",
        default=None,
        help="Override recovery timestamp (ISO-8601 with timezone) for deterministic runs.",
    )
    args = _Arguments()
    _ = parser.parse_args(list(argv), namespace=args)
    try:
        now = _parse_now(args.now)
        report = recover_schedule_occurrences(
            args.db,
            now=now,
            process_control=SYSTEM_PROCESS_CONTROL,
            darwin=sys.platform == "darwin",
            schedule_ids=args.schedule_ids,
            all_unknown=args.all_unknown,
            dry_run=args.dry_run,
            force_failed=args.force_failed,
        )
    except (ScheduleRecoveryError, ValueError) as exc:
        print(json.dumps({"refused": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report.to_payload(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
