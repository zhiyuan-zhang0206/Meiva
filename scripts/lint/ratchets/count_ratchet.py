# meiva:note
# A count ratchet freezes how often something occurs in the tracked governed files as
# `kind -> path -> count` in a committed JSON baseline. The tree must equal the baseline
# exactly: growth is a new occurrence, and a shrink is recorded with `--write-baseline`. The
# baseline may not grow against the comparison commit's (`LINT_STRUCTURE_BASELINE_BASE`, else
# the merge base with `origin/main`): no kind's total may rise and, when the ratchet pins sites,
# no recorded path's count either. A kind the comparison commit does not record yet is frozen
# at its first count. `scripts/lint/config_plane.py` and `vocabulary.py` are its instances.

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

type Counts = dict[str, dict[str, int]]


@dataclass(frozen=True, slots=True)
class CountRatchet:
    """What one ratchet counts, where it looks, and how its failures read."""

    name: str
    script: str
    baseline: str
    kinds: tuple[str, ...]
    unit: str
    governed: Callable[[str], bool]
    count: Callable[[str, str], Counter[str]]
    remedy: str
    pin_sites: bool


def is_test_path(path: str) -> bool:
    """Tests follow production code, so no ratchet counts them."""
    parts = path.split("/")
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or name == "conftest.py"
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 — local git query, no shell
        ["git", *args], cwd=repo_root, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def measure(ratchet: CountRatchet, repo_root: Path) -> Counts:
    """`kind -> path -> count` over the tracked and unignored governed files of the tree."""
    measured: Counts = {kind: {} for kind in ratchet.kinds}
    listed = _git(repo_root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for path in sorted(listed.split("\0")):
        if not path or not ratchet.governed(path) or not (repo_root / path).is_file():
            continue
        source = (repo_root / path).read_text(encoding="utf-8")
        for kind, count in ratchet.count(path, source).items():
            if count:
                measured[kind][path] = count
    return measured


def _parse_table(text: str, where: str) -> Counts:
    raw: object = json.loads(text)  # pyright: ignore[reportAny]
    if not isinstance(raw, dict):
        raise TypeError(f"{where}: the baseline must map kinds to sites")
    table: dict[object, object] = dict(raw.items())  # pyright: ignore[reportUnknownArgumentType]
    parsed: Counts = {}
    for kind, sites in table.items():
        if not isinstance(kind, str):
            raise TypeError(f"{where}: the baseline must map kinds to sites")
        parsed[kind] = _parse_sites(sites, f"{where}: {kind}")
    return parsed


def _parse_sites(value: object, where: str) -> dict[str, int]:
    if not isinstance(value, dict):
        raise TypeError(f"{where} must map paths to positive counts")
    entries: dict[object, object] = dict(value.items())  # pyright: ignore[reportUnknownArgumentType]
    sites: dict[str, int] = {}
    for path, count in entries.items():
        if not isinstance(path, str) or not isinstance(count, int) or count <= 0:
            raise ValueError(f"{where} must map paths to positive counts")
        sites[path] = count
    return sites


def parse_baseline(ratchet: CountRatchet, text: str, where: str) -> Counts:
    """The committed baseline, which must name exactly the ratchet's kinds."""
    parsed = _parse_table(text, where)
    if set(parsed) != set(ratchet.kinds):
        raise ValueError(f"{where}: the baseline must name exactly the kinds {list(ratchet.kinds)}")
    return parsed


def render(ratchet: CountRatchet, measured: Counts) -> str:
    ordered = {kind: dict(sorted(measured[kind].items())) for kind in ratchet.kinds}
    return json.dumps(ordered, indent=2) + "\n"


def tree_problems(ratchet: CountRatchet, measured: Counts, baseline: Counts) -> list[str]:
    """The tree must equal the baseline: growth is a new occurrence, shrinkage is unrecorded."""
    problems: list[str] = []
    for kind in ratchet.kinds:
        for path in sorted(set(measured[kind]) | set(baseline[kind])):
            found, allowed = measured[kind].get(path, 0), baseline[kind].get(path, 0)
            if found > allowed:
                problems.append(
                    f"{path}: {found} {kind} {ratchet.unit}(s), the baseline allows {allowed}. "
                    f"{ratchet.remedy}"
                )
            elif found < allowed:
                problems.append(
                    f"{path}: {kind} shrank from {allowed} to {found}; record it with "
                    f"`.venv/bin/python {ratchet.script} --write-baseline`."
                )
    return problems


def growth_problems(ratchet: CountRatchet, baseline: Counts, base: Counts) -> list[str]:
    """The baseline may not grow against the comparison commit's recorded kinds."""
    problems: list[str] = []
    for kind in ratchet.kinds:
        if kind not in base:
            continue
        total, base_total = sum(baseline[kind].values()), sum(base[kind].values())
        if total > base_total:
            problems.append(
                f"baseline {kind}: {total} {ratchet.unit}s, the comparison commit allows "
                f"{base_total}."
            )
        if not ratchet.pin_sites:
            continue
        for path, count in sorted(baseline[kind].items()):
            if path in base[kind] and count > base[kind][path]:
                problems.append(f"baseline {kind}: {path} rose from {base[kind][path]} to {count}.")
    return problems


def comparison_baseline(
    ratchet: CountRatchet, repo_root: Path, base_ref: str | None
) -> Counts | None:
    commit = (
        _git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}")
        if base_ref is not None
        else _git(repo_root, "merge-base", "HEAD", "origin/main")
    ).strip()
    listed = _git(repo_root, "ls-tree", "--name-only", commit, "--", ratchet.baseline).strip()
    if not listed:
        return None
    where = f"{commit}:{ratchet.baseline}"
    return _parse_table(_git(repo_root, "show", where), where)


def run(ratchet: CountRatchet, argv: list[str], *, repo_root: Path, base_ref: str | None) -> int:
    """The gate's exit code; `--write-baseline` first records the tree as the baseline."""
    unknown = [argument for argument in argv if argument != "--write-baseline"]
    if unknown:
        print(
            f"error: unexpected arguments {unknown}; the lint scans the whole tree", file=sys.stderr
        )
        return 2
    measured = measure(ratchet, repo_root)
    path = repo_root / ratchet.baseline
    if "--write-baseline" in argv:
        _ = path.write_text(render(ratchet, measured), encoding="utf-8")
    baseline = parse_baseline(ratchet, path.read_text(encoding="utf-8"), ratchet.baseline)
    problems = tree_problems(ratchet, measured, baseline)
    base = comparison_baseline(ratchet, repo_root, base_ref)
    if base is not None:
        problems.extend(growth_problems(ratchet, baseline, base))
    for problem in problems:
        print(f"{ratchet.name}: {problem}", file=sys.stderr)
    return 1 if problems else 0
