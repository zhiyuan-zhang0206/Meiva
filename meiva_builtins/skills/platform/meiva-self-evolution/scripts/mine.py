#!/usr/bin/env python3
"""Cluster a dataset's failed / fumbled runs by the skills they read.

Reads a dataset `collect.py` wrote and prints a markdown digest: one section per
skill, each listing its bad runs with the concrete failure signals (runs that
read no skill land in `(unattributed)`). It makes no judgment of its own; the
reader opens the real traces and decides.

    python <skill folder>/scripts/mine.py [dataset.jsonl]

With no path, it reads the newest dataset under `$MEIVA_HOME`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from base.host.boundary.options import options
from base.host.boundary.untyped import object_of

# `record_shape` is a sibling in this skill's own scripts/ dir, not an importable
# package (PYTHONSAFEPATH=1 keeps a script's own directory off sys.path) —
# restore it for the sibling import used below. Structure Rule 6 recognizes
# this exact __file__-derived, within-skill shape as the endorsed guard.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_shape import Record

_RECORD = TypeAdapter(Record)

UNATTRIBUTED = "(unattributed)"
BAD_LABELS = ("failed", "fumbled")


# meiva:note
# One dataset line's record, checked field by field against `record_shape.Record`, or a
# `ValidationError` naming the field and the value it received. A field the shape does not name is
# dropped here: add it to the shape in the same change that starts writing it. Only the keys a
# dataset may legitimately lack are optional; a required one that is missing is a broken line, not
# a record with a default.
def _read_record(value: object) -> Record:
    return _RECORD.validate_python(value, strict=True)


def load_records(path: Path) -> list[Record]:
    with path.open(encoding="utf-8") as f:
        return [_read_record(object_of(json.loads, line)) for line in f if line.strip()]


def cluster_by_skill(records: list[Record]) -> dict[str, list[Record]]:
    """Bucket the bad runs under each skill they touched. A run touching two
    skills appears under both — attribution is a suspicion, not a partition."""
    clusters: dict[str, list[Record]] = defaultdict(list)
    for rec in records:
        if rec["label"] not in BAD_LABELS:
            continue
        skills = rec["skills_touched"] or [UNATTRIBUTED]
        for skill in skills:
            clusters[skill].append(rec)
    return clusters


def _oneline(text: str, limit: int = 140) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    return collapsed[:limit] + ("..." if len(collapsed) > limit else "")


def _signals(rec: Record) -> str:
    counts = {
        "corrections": len(rec["corrections"]),
        "peer_feedback": len(rec["peer_feedback"]),
        "reprompts": len(rec["followup_prompts"]),
        "failed_turns": rec["failed_turns"],
        "tool_failures": rec["tool_failures"],
        "compactions": rec["compactions"],
    }
    bits = ["ended-in-failure"] if rec["ended_in_failure"] else []
    bits += [f"{name}={count}" for name, count in counts.items() if count]
    return ", ".join(bits) or "(no signal)"


def render(clusters: dict[str, list[Record]]) -> str:
    if not clusters:
        return "No failed or fumbled runs.\n"
    lines: list[str] = []
    for bucket, recs in sorted(clusters.items(), key=lambda kv: -len(kv[1])):
        failed = sum(1 for r in recs if r["label"] == "failed")
        fumbled = sum(1 for r in recs if r["label"] == "fumbled")
        lines.append(f"## {bucket} — {len(recs)} bad runs ({failed} failed, {fumbled} fumbled)")
        for r in recs:
            lines.append(
                f"- agent {r['alias'] or r['agent']} [{r['label']}] "
                f'"{_oneline(r["task_prompt"])}"  ({_signals(r)})'
            )
        lines.append("")
    return "\n".join(lines)


def _newest_dataset(home: Path) -> Path:
    datasets = sorted((home / "self_evolution" / "dataset").glob("*.jsonl"))
    if not datasets:
        raise FileNotFoundError("no dataset yet: run collect.py first")
    return datasets[-1]


# meiva:note
# The one flag this entry reads: the dataset to mine, or nothing for the newest.
@dataclass(frozen=True)
class DatasetOption:
    dataset: str | None


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Cluster a dataset's failed/fumbled runs by skill (markdown digest).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _ = p.add_argument(
        "dataset", nargs="?", default=None, help="dataset JSONL path (default: the newest)"
    )
    return p.parse_args(list(argv))


def main(argv: Sequence[str], *, home: Path) -> None:
    dataset = options(parse_args(argv), DatasetOption).dataset
    path = Path(dataset) if dataset else _newest_dataset(home)
    records = load_records(path)
    print(f"# Failure clusters: {path.name} ({len(records)} runs total)\n")
    print(render(cluster_by_skill(records)))


if __name__ == "__main__":
    from base.paths import meiva_home

    main(sys.argv[1:], home=meiva_home())
