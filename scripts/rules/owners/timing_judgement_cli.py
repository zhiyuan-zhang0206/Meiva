# meiva:note
# The command-line entry of the timing-judgement rule: it finds the test files, reads the baseline and
# writes the one `--write-baseline` produces, so `scripts/rules/owners/timing_judgement.py` decides everything
# and never reads a file to learn what it governs (the shape `clock_lattice_cli.py` set).
from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path

# meiva:link scripts/docs/scripts.md
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.rules.contracts import is_test_path, object_of  # noqa: E402
from scripts.rules.meizel_adapter import (  # noqa: E402
    SourceTree,
    StructureToolError,
    changed_scope,
    is_mapping,
    is_object_list,
    pytest_test_hosts,
    read_utf8_text,
    source_tree,
    split_only,
)
from scripts.rules.owners import timing_judgement  # noqa: E402

BASELINE = Path("meizel.timing_baseline.json")


def _targets(argv: list[str], *, root: Path) -> list[Path]:
    if argv:
        return [Path(argument).resolve() for argument in argv]
    hosts = pytest_test_hosts((root / "pyproject.toml").read_text(encoding="utf-8"))
    return [root / host for host in hosts if (root / host).is_dir()]


def _python_files(roots: list[Path]) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        if root.is_file() and root.suffix == ".py":
            files.append(root)
        elif root.is_dir():
            files.extend(root.rglob("*.py"))
    return [f for f in files if "__pycache__" not in f.parts]


def _test_files(tree: SourceTree, paths: list[Path], root: Path) -> list[tuple[str, str]]:
    # meiva:note
    # (relative path, text) for the readable test files among `paths`.
    pairs: list[tuple[str, str]] = []
    for path in paths:
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        text = read_utf8_text(tree, path)
        if text is not None and is_test_path(rel):
            pairs.append((rel, text))
    return pairs


# meiva:note
# One string field of a baseline entry. A baseline this cannot read is a broken baseline, not an
# empty one: it stops here with the field's name instead of returning a shorter set that would read
# as "these sites are gone".
def _text_field(entry: Mapping[str, object], name: str) -> str:
    value = entry.get(name)
    if not isinstance(value, str):
        raise StructureToolError(f"timing baseline entry has no string {name!r}: {value!r}")
    return value


# meiva:note
# The baseline's entries, read through the untyped readers: `json.loads` is `Any`, so the document is
# narrowed to a mapping of `object`s and each entry's three strings are checked.
def _baseline_entries(path: Path) -> frozenset[tuple[str, str, str]]:
    if not path.is_file():
        return frozenset()
    document = object_of(json.loads, path.read_text(encoding="utf-8"))
    if not is_mapping(document):
        raise StructureToolError(f"timing baseline {path} is not an object")
    sites = document.get("sites", ())
    if not is_object_list(sites):
        raise StructureToolError(f"timing baseline {path} has no list of sites")
    keys: list[tuple[str, str, str]] = []
    for entry in sites:
        if not is_mapping(entry):
            raise StructureToolError(f"timing baseline {path} has a site that is not an object")
        keys.append(
            (
                _text_field(entry, "path"),
                _text_field(entry, "function"),
                _text_field(entry, "comparison"),
            )
        )
    return frozenset(keys)


def _write(baseline_path: Path, files: list[tuple[str, str]]) -> int:
    sites = {key for rel, text in files for key in timing_judgement.site_keys(text, rel)}
    payload: dict[str, object] = {
        "note": (
            "Timing judgements that predate the rule (the original inventory, re-scanned). "
            "Regenerate with --write-baseline and treat the diff as the review."
        ),
        "sites": [
            {"path": path, "function": function, "comparison": comparison}
            for path, function, comparison in sorted(sites)
        ],
    }
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"timing-guard: {len(sites)} baseline site(s) written to {BASELINE}")
    return 0


def _arguments(argv: list[str]) -> tuple[list[str], bool, bool]:
    # meiva:note
    # (targets and flags left for split_only, --write-baseline, --hints).
    arguments = list(argv)
    write_baseline = "--write-baseline" in arguments
    hints = "--hints" in arguments
    return [a for a in arguments if a not in ("--write-baseline", "--hints")], write_baseline, hints


def _judge(
    tree: SourceTree,
    files: list[tuple[str, str]],
    root: Path,
    only: list[str] | None,
    *,
    hints: bool,
) -> int:
    scope = changed_scope(tree, only, inputs=(BASELINE.as_posix(),))
    found = timing_judgement.findings(
        files, baseline=_baseline_entries(root / BASELINE), scope=scope
    )
    for rel, line, message in found:
        print(f"{rel}:{line}: error: {message}")
    if hints:
        judged = [text for rel, text in files if scope is None or rel in scope]
        print(
            f"timing-guard: {sum(t.count('wait_for(') for t in judged)} `asyncio.wait_for(` call site(s) are not judged."
        )
    if not found:
        return 0
    print(
        f"\n{len(found)} timing judgement(s). See the docstring at the top of "
        "scripts/rules/owners/timing_judgement.py: assert a counted fact, or state why a clock is the "
        "only judge left.",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str], *, repo_root: Path) -> int:
    root = repo_root
    tree = source_tree(root)
    arguments, write_baseline, hints = _arguments(argv)
    arguments, only = split_only(arguments)
    missing = [argument for argument in arguments if not Path(argument).exists()]
    if missing:
        print(f"error: target path(s) not found: {', '.join(missing)}", file=sys.stderr)
        return 1
    files = _test_files(tree, _python_files(_targets(arguments, root=root)), root)
    if write_baseline:
        return _write(root / BASELINE, files)
    return _judge(tree, files, root, only, hints=hints)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], repo_root=Path.cwd()))
