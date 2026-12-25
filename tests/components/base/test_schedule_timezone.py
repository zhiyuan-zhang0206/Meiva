from __future__ import annotations

import ast
from pathlib import Path
from zoneinfo import available_timezones

import pytest

from meiva_meta_harness.agent_host.daemon.schedules.builtin_schedules import (
    BuiltinSchedule,
    load_manifest,
)

_SCHEDULES = Path(__file__).resolve().parents[3] / "schedules"
_BUILTINS = load_manifest(_SCHEDULES / "manifest.json")
_IANA = available_timezones()
assert "Asia/Shanghai" in _IANA, "no tz database available; the zone-name check cannot run"


def _tree(entry: BuiltinSchedule) -> ast.Module:
    return ast.parse((_SCHEDULES / entry.script).read_text(encoding="utf-8"))


def _entry_name(entry: object) -> str:
    assert isinstance(entry, BuiltinSchedule)
    return entry.name


@pytest.mark.parametrize("entry", _BUILTINS, ids=_entry_name)
def test_no_template_hardcodes_an_iana_timezone(entry: BuiltinSchedule) -> None:
    literals = [
        node.value
        for node in ast.walk(_tree(entry))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    named = [v for v in literals if "/" in v and v in _IANA]
    assert named == [], f"{entry.script} hard-codes {named}"
