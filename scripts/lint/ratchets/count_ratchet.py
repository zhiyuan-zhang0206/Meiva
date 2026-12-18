# meiva:note
# A count ratchet caps how often something occurs in the tracked governed files. The committed
# JSON baseline records `kind -> path -> count` as of its last `--write-baseline`; only each
# kind's total is enforced. The lint fails only when a kind's total in the tree rises above the
# baseline's, or when the baseline's total rises above the comparison commit's
# (`LINT_STRUCTURE_BASELINE_BASE`, else the merge base with `origin/main`). A decrease passes
# without touching the baseline, and an occurrence may move between files. `--write-baseline`
# tightens the cap to the tree. A kind the comparison commit does not record yet is capped at
# its first count. `scripts/lint/config_plane.py` and `vocabulary.py` are its instances.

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
    """A kind whose total in the tree rose above the baseline's; a decrease is not a problem."""
    problems: list[str] = []
    for kind in ratchet.kinds:
        found, allowed = sum(measured[kind].values()), sum(baseline[kind].values())
        if found <= allowed:
            continue
        grew = ", ".join(
            f"{path} ({baseline[kind].get(path, 0)} -> {count})"
            for path, count in sorted(measured[kind].items())
            if count > baseline[kind].get(path, 0)
        )
        problems.append(
            f"{kind}: {found} {ratchet.unit}(s), the baseline allows {allowed}; more than the "
            f"baseline recorded in {grew}. {ratchet.remedy}"
        )
    return problems


def growth_problems(ratchet: CountRatchet, baseline: Counts, base: Counts) -> list[str]:
    """A kind whose baseline total rose above the comparison commit's."""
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
    """The gate's exit code; `--write-baseline` first tightens the baseline to the tree."""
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
