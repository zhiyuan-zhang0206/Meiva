# meiva:note
# What a new test fixture may call a credential: `fixture-`, and nothing else.
#
# GitGuardian reads the shape of a value, not the code around it. It reported a
# password fixture out of `base/log/tests` as a Generic Password -- on a line whose ruff
# suppression (`# noqa: S105`) means nothing to a scanner. A guard that asks a checker to trust an
# author's comment is backwards; the value's prefix is the one thing both a reader and a scanner
# can check. (The offending value is not quoted here: writing it down is what made the scanner
# report it again, one pull request later.)
#
# The scan is textual on purpose: the line that started this was an assignment inside a
# parametrized string, so an AST walk would have missed it.
#
# Its subject is the checked-out repository, like the other `test_lint_*` gates beside it: the
# selector pins those into every candidate set, so this runs on a pull request that changes nothing
# under `tests/` -- which is exactly the pull request that adds a fixture.
#
# It complements the redaction rule: `base/log/redaction.py` masks a value logged under a
# secret-named field on the way to disk, and this keeps a test fixture from being mistaken for a
# credential before it ever reaches a log.
#
# Pre-existing fixtures are in `fixture_secret_baseline.json`, each with the value's `sha256`
# prefix and one of three reasons. The table is a snapshot, not a permission: change the value and
# the entry stops matching, which turns the line red and forces a fresh decision.

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BASELINE = Path(__file__).with_name("fixture_secret_baseline.json")
_PREFIX = "fixture-"
# meiva:note
# The redaction rule's own output. A line asserting `MEIVA_API_TOKEN=***` states what the record
# must contain after masking, so it is not a fixture value at all.
_MASKED = "***"
_ASSIGNMENT = re.compile(
    r"""\b([A-Z][A-Z0-9_]*(?:_TOKEN|_PASSWORD|_SECRET))\b\s*[:=]\s*["']?([^"'\s,)]*)"""
)
_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".worktrees", "site-packages"}


def _offenders() -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path in sorted(_REPO_ROOT.rglob("*.py")):
        relative = path.relative_to(_REPO_ROOT)
        if _SKIP_DIRS & set(relative.parts) or "tests" not in relative.parts:
            continue
        # meiva:note
        # This file states the pattern it forbids, so it matches itself; the guard is not a
        # fixture.
        if path.name == Path(__file__).name:
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            for match in _ASSIGNMENT.finditer(line):
                value = match.group(2)
                if not value or value.startswith(("$", "{", "(", "=", "\\")):
                    continue
                if value.startswith(_MASKED):
                    continue
                found.append((str(relative), match.group(1), value))
    return found


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def _baseline_sha8s(baseline: dict[str, object], path: str, name: str) -> set[object]:
    entries = baseline.get(path, [])
    assert is_object_list(entries)
    return {
        entry["sha8"] for entry in entries if is_object_dict(entry) and entry.get("name") == name
    }


def test_a_new_test_fixture_naming_a_secret_says_it_is_a_fixture() -> None:
    baseline = object_of(json.loads, _BASELINE.read_text(encoding="utf-8"))
    assert is_object_dict(baseline)
    unexplained = [
        f"{path} :: {name} :: {value!r}"
        for path, name, value in _offenders()
        if not value.startswith(_PREFIX)
        and _digest(value) not in _baseline_sha8s(baseline, path, name)
    ]

    assert not unexplained, (
        "a test fixture that names a credential must use a value starting with "
        f"{_PREFIX!r}; scanners read the value's shape, not the code around it:\n"
        + "\n".join(unexplained)
    )
