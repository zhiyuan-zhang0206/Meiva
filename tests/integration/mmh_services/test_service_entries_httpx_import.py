"""Check each service's HTTPX import policy from a fresh interpreter and home."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Process profile and whether the entry loads HTTPX during import.
ENTRIES: dict[str, tuple[str, bool]] = {
    "memory-indexer": ("gateway", True),
    "memory-search": ("gateway", False),
    "browser-mcp": ("runner", True),
}
_PROBE = Path(__file__).with_name("child_httpx_probe.py")


@pytest.mark.parametrize("entry", list(ENTRIES))
def test_service_entry_httpx_import_policy(entry: str, tmp_path: Path) -> None:
    profile, loads_httpx = ENTRIES[entry]
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    env.update(
        MEIVA_HOME=str(home),
        MEIVA_PROCESS_PROFILE=profile,
    )
    proc = subprocess.run(  # noqa: S603 — fixed argv, sys.executable is trusted
        [sys.executable, "-X", "utf8", str(_PROBE), entry],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = object_of(json.loads, proc.stdout.strip().splitlines()[-1])
    assert is_object_dict(report)

    assert report["httpx_loaded"] is loads_httpx, f"Unexpected HTTPX import for {entry}"
