from __future__ import annotations

import ast
import re
from pathlib import Path

from meizel.api import roles_at, select_packages

_REPO = Path(__file__).resolve().parents[3]

_SCAN_DIRS = select_packages(roles_at(_REPO), "application")

_MARKER_CLEAR = re.compile(r"last_turn_fatal_at\s*=\s*NULL")
_MARKER_STAMP = re.compile(r"COALESCE\(\s*last_turn_fatal_at\s*,\s*clock_timestamp\(\)\s*\)")
_UPDATE_AGENTS_META = re.compile(
    r"\bUPDATE\s+agents_meta(?:\s+(?:AS\s+)?\w+)?\s+SET\s+", re.IGNORECASE
)
_UPDATE_INBOUNDS = re.compile(
    r"\bUPDATE\s+inbound_messages(?:\s+(?:AS\s+)?\w+)?\s+SET\s+", re.IGNORECASE
)
_ASSIGNMENTS_END = re.compile(r"\b(?:WHERE|RETURNING)\b", re.IGNORECASE)
_RETIRED_STATUS_WRITE = re.compile(r"\bstatus\s*=\s*'terminated'", re.IGNORECASE)


def _python_files() -> list[Path]:
    files: list[Path] = []
    for directory in _SCAN_DIRS:
        files.extend(
            path
            for path in sorted((_REPO / directory).rglob("*.py"))
            if "tests" not in path.relative_to(_REPO).parts
        )
    return files


def test_agent_updates_never_write_the_retired_status() -> None:
    writers: set[str] = set()
    for path in _python_files():
        text = path.read_text(encoding="utf-8")
        if "terminated" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for match in _UPDATE_AGENTS_META.finditer(node.value):
                    assignments = _ASSIGNMENTS_END.split(node.value[match.end() :], maxsplit=1)[0]
                    if _RETIRED_STATUS_WRITE.search(assignments):
                        writers.add(path.relative_to(_REPO).as_posix())
    assert not writers, f"Production writes of the retired status: {sorted(writers)}"


def test_marker_clear_sites_are_enumerated() -> None:
    clearers = {
        path.relative_to(_REPO).as_posix()
        for path in _python_files()
        if _MARKER_CLEAR.search(path.read_text(encoding="utf-8"))
    }
    assert clearers == {"agent/runtime/turn_stamp.py"}


def test_marker_stamp_sites_are_enumerated() -> None:
    stampers = {
        path.relative_to(_REPO).as_posix()
        for path in _python_files()
        if _MARKER_STAMP.search(path.read_text(encoding="utf-8"))
    }
    assert stampers == {"agent/ownership/hosted.py"}


def test_wake_and_watchdog_use_the_shared_recovery_predicates() -> None:
    expectations = {
        "services/agent_runner/agent_host/scheduling/pending_wakes.py": [
            "PENDING_WAKE_RETRIES_HALT"
        ],
        "services/wake/delivery_watchdog/daemon.py": [
            "RECOVERY_BREAKER_CLEAR",
            "FRESH_RECOVERY_CHAT",
        ],
    }
    for rel, names in expectations.items():
        text = (_REPO / rel).read_text(encoding="utf-8")
        for name in names:
            assert name in text, f"{rel} lost its {name} reference"


def test_the_breaker_owns_all_halt_state_writes() -> None:
    meta_assignment = re.compile(
        r"\b(?:permanent_reject_streak|last_permanent_reject_reason|recovery_halted_at)\s*="
    )
    inbound_assignment = re.compile(r"\brecovery_held_at\s*=")
    writers: set[str] = set()
    for path in _python_files():
        text = path.read_text(encoding="utf-8")
        if not meta_assignment.search(text) and not inbound_assignment.search(text):
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for match in _UPDATE_AGENTS_META.finditer(node.value):
                    if meta_assignment.search(
                        _ASSIGNMENTS_END.split(node.value[match.end() :], maxsplit=1)[0]
                    ):
                        writers.add(path.relative_to(_REPO).as_posix())
                for match in _UPDATE_INBOUNDS.finditer(node.value):
                    if inbound_assignment.search(
                        _ASSIGNMENTS_END.split(node.value[match.end() :], maxsplit=1)[0]
                    ):
                        writers.add(path.relative_to(_REPO).as_posix())
    assert writers == {"base/agents/recovery/breaker.py"}
