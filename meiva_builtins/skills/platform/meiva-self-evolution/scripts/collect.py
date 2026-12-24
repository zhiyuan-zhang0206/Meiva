#!/usr/bin/env python3
"""Collect the runs of a time window into a dataset, through the `meiva` CLI only.

`meiva agents ls` names every Agent in the cluster, on every host, and each
active one's `meiva agents timeline` is read to its end. Writes one record per
Agent to `$MEIVA_HOME/self_evolution/dataset/<stamp>.jsonl` and what could not
be read to `<stamp>.coverage.json` beside it. Exits 1 when anything is missing.

The dataset holds real conversations: it stays in that directory, readable by
its owner only.

    python <skill folder>/scripts/collect.py [--days 7 | --from DATE [--to DATE]]
        [--agent ALIAS_OR_UUID ...] [--skill NAME]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypedDict

from base.api_contracts.conversation.timeline_v4 import (
    MAX_TIMELINE_PAGE_LIMIT,
    TimelineBodyState,
    TimelineItemV4,
    TimelinePageV4,
)
from base.host.boundary.options import options

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record import Subject, build_record
from record_shape import Record

# A label prefix that marks a benchmark or probe Agent, which is no real run.
TEST_PREFIX = "TEST-"


class Reply(NamedTuple):
    code: int
    out: str
    err: str


# Runs one `meiva` command, given its arguments.
type Meiva = Callable[[Sequence[str]], Reply]


class Listed(NamedTuple):
    subject: Subject
    last_active_at: datetime | None


class Roster(NamedTuple):
    agents: list[Listed]
    unavailable_hosts: list[str]
    skipped_rows: list[str]


class Failure(TypedDict):
    agent: str
    error: str


class Coverage(TypedDict):
    start: str
    end: str
    unavailable_hosts: list[str]
    skipped_rows: list[str]
    failed_agents: list[Failure]
    unknown_agents: list[str]
    agents_read: int
    inactive_agents: int
    test_agents_excluded: int
    incomplete_bodies: int


class Collected(NamedTuple):
    records: list[Record]
    coverage: Coverage


def run_meiva(arguments: Sequence[str]) -> Reply:
    done = subprocess.run(["meiva", *arguments], capture_output=True, text=True, check=False)
    return Reply(done.returncode, done.stdout, done.stderr)


def parse_roster(reply: Reply) -> Roster:
    if reply.code != 0:
        raise RuntimeError(f"`meiva agents ls` failed: {reply.err.strip()}")
    header, *lines = reply.out.splitlines()
    names = header.split("\t")
    agents: list[Listed] = []
    for line in lines:
        row = dict(zip(names, line.split("\t"), strict=True))
        active = row["last_active_at"]
        agents.append(
            Listed(
                Subject(
                    agent=row["uuid"],
                    alias=None if row["alias"] == "-" else int(row["alias"]),
                    harness=row["harness"],
                    label_text=None if row["label"] == "-" else row["label"],
                ),
                None if active == "-" else datetime.fromisoformat(active),
            )
        )
    notes = reply.err.splitlines()
    return Roster(
        agents,
        [line.removeprefix("incomplete: ") for line in notes if line.startswith("incomplete: ")],
        [line for line in notes if line.startswith("skipped roster row")],
    )


def read_timeline(meiva: Meiva, agent: str) -> list[TimelineItemV4]:
    items: list[TimelineItemV4] = []
    after = "0"
    while True:
        reply = meiva(
            ["agents", "timeline", agent, "--after", after, "--limit", str(MAX_TIMELINE_PAGE_LIMIT)]
        )
        if reply.code != 0:
            raise RuntimeError(reply.err.strip() or f"`meiva agents timeline` exited {reply.code}")
        page = TimelinePageV4.model_validate_json(reply.out)
        items.extend(page.items)
        if page.next_after_seq is None:
            return items
        after = str(page.next_after_seq)


def _names(subject: Subject) -> set[str]:
    return {subject.agent, str(subject.alias)}


class Chosen(NamedTuple):
    agents: list[Subject]
    inactive: int
    test: int


def _choose(agents: Sequence[Listed], start: datetime, wanted: set[str]) -> Chosen:
    """The agents whose timelines can hold work of the window, and how many were left out.

    Only a last activity before the window rules one out. An agent with none listed (`-`) has no
    turn record or an unreadable one, which does not say it did nothing, so it is read.
    """
    asked = [listed for listed in agents if not wanted or wanted & _names(listed.subject)]
    active = [
        listed.subject
        for listed in asked
        if listed.last_active_at is None or listed.last_active_at >= start
    ]
    real = [s for s in active if wanted or not (s.label_text or "").startswith(TEST_PREFIX)]
    return Chosen(real, len(asked) - len(active), len(active) - len(real))


def collect(
    meiva: Meiva, start: datetime, end: datetime, *, agents: Sequence[str], skill: str | None
) -> Collected:
    roster = parse_roster(meiva(["agents", "ls"]))
    wanted = set(agents)
    named = {name for listed in roster.agents for name in _names(listed.subject)}
    coverage = Coverage(
        start=start.isoformat(),
        end=end.isoformat(),
        unavailable_hosts=roster.unavailable_hosts,
        skipped_rows=roster.skipped_rows,
        failed_agents=[],
        unknown_agents=sorted(wanted - named),
        agents_read=0,
        inactive_agents=0,
        test_agents_excluded=0,
        incomplete_bodies=0,
    )
    records: list[Record] = []
    chosen = _choose(roster.agents, start, wanted)
    coverage["inactive_agents"] = chosen.inactive
    coverage["test_agents_excluded"] = chosen.test
    for subject in chosen.agents:
        try:
            items = read_timeline(meiva, subject.agent)
        # One unreadable Agent is a gap to report, not a reason to lose the others.
        except (RuntimeError, ValueError) as error:
            coverage["failed_agents"].append(Failure(agent=subject.agent, error=str(error)))
            continue
        coverage["agents_read"] += 1
        record = build_record(subject, items, start, end)
        if record is None or (skill is not None and skill not in record["skills_touched"]):
            continue
        coverage["incomplete_bodies"] += sum(
            1 for item in items if item.body_state is not TimelineBodyState.AVAILABLE
        )
        records.append(record)
    return Collected(records, coverage)


def gaps(coverage: Coverage) -> list[str]:
    return [
        *(f"host did not answer: {host}" for host in coverage["unavailable_hosts"]),
        *coverage["skipped_rows"],
        *(f"agent not read: {f['agent']}: {f['error']}" for f in coverage["failed_agents"]),
        *(f"no such agent: {name}" for name in coverage["unknown_agents"]),
    ]


def _private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        _ = stream.write(text)


def write(collected: Collected, out_dir: Path, stamp: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dataset = out_dir / f"{stamp}.jsonl"
    _private(dataset, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in collected.records))
    _private(out_dir / f"{stamp}.coverage.json", json.dumps(collected.coverage, indent=2) + "\n")
    return dataset


@dataclass(frozen=True)
class CollectOptions:
    days: int | None
    start: str | None
    end: str | None
    agent: list[str] | None
    skill: str | None


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect a window's runs into a dataset.")
    window = parser.add_mutually_exclusive_group()
    _ = window.add_argument("--days", type=int, help="days before --to (default: 7)")
    _ = window.add_argument("--from", dest="start", help="ISO date or time, UTC unless it says")
    _ = parser.add_argument("--to", dest="end", help="ISO date or time (default: now)")
    _ = parser.add_argument("--agent", action="append", help="alias or UUID (repeatable)")
    _ = parser.add_argument("--skill", help="keep only runs that read this skill")
    return parser.parse_args(list(argv))


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def main(argv: Sequence[str], *, home: Path, now: datetime, meiva: Meiva) -> int:
    opts = options(parse_args(argv), CollectOptions)
    end = now if opts.end is None else _instant(opts.end)
    days = 7 if opts.days is None else opts.days
    start = end - timedelta(days=days) if opts.start is None else _instant(opts.start)
    if start >= end:
        raise ValueError(f"empty window: {start.isoformat()} to {end.isoformat()}")
    collected = collect(meiva, start, end, agents=opts.agent or (), skill=opts.skill)
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H%M%S%fZ")
    dataset = write(collected, home / "self_evolution" / "dataset", stamp)
    coverage = collected.coverage
    print(f"{len(collected.records)} runs from {coverage['agents_read']} agents: {dataset}")
    missing = gaps(coverage)
    if missing:
        print("INCOMPLETE: this dataset does not cover the whole cluster.", file=sys.stderr)
        print(*missing, sep="\n", file=sys.stderr)
    return 1 if missing else 0


if __name__ == "__main__":
    from base.paths import meiva_home

    sys.exit(main(sys.argv[1:], home=meiva_home(), now=datetime.now(UTC), meiva=run_meiva))
