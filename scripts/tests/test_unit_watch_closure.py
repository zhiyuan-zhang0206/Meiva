"""Each watched Python unit's static import closure stays inside its watch prefixes.

A release diff restarts a unit only when it touches one of its watch prefixes
(`scripts/host_ops/units.py`). A module the unit imports outside them would keep running old code; a
prefix the closure never reaches restarts the unit for nothing. The closure is read with the CI
selector's own import facts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci.test_impact import module_closure
from scripts.host_ops.units import WATCH, WATCH_MODULES

_ROOT = Path(__file__).resolve().parents[2]


def _watched(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == rule or (rule.endswith("/") and path.startswith(rule)) for rule in prefixes)


@pytest.mark.parametrize("kind", sorted(WATCH))
def test_closure_matches_the_watch_prefixes(kind: str) -> None:
    files, gaps = module_closure(_ROOT, WATCH_MODULES[kind])
    prefixes = WATCH[kind]
    assert files, f"{kind}: no source file"
    assert not gaps, f"{kind}: module loads the import facts cannot bound: {gaps}"
    outside = sorted(path for path in files if not _watched(path, prefixes))
    assert not outside, f"{kind}: closure files outside its watch prefixes: {outside}"
    unused = [rule for rule in prefixes if not any(_watched(path, (rule,)) for path in files)]
    assert not unused, f"{kind}: watch prefixes its closure never reaches: {unused}"
