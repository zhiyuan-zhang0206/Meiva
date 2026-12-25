"""Fresh executable preludes are explicit; imports and embedded calls keep sinks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.tests.host_pipe import live_host_control

_ROOT = Path(__file__).resolve().parents[3]


_CHILD = Path(__file__).with_name("_logging_entry_child.py")


def run_probe(scenario: str, home: Path, *extra: str) -> dict[str, object]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    env["MEIVA_HOME"] = str(home)
    # meiva:note
    # The no-agent-child scenario enters the exec child, which treats an end-of-file
    # control pipe as a dead host and kills its process group; a live pipe stands in for the host.
    with live_host_control() as stdin:
        child = subprocess.run(  # noqa: S603 — this interpreter, fixed child script, private home
            [sys.executable, "-I", "-B", str(_CHILD), scenario, str(_ROOT), *extra],
            env=env,
            stdin=stdin,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert child.returncode == 0, child.stderr
    parsed = object_of(json.loads, child.stdout.splitlines()[-1])
    assert is_object_dict(parsed)
    return parsed


def test_import_and_embedded_dispatch_preserve_caller_logging(tmp_path: Path) -> None:
    observed = run_probe("import_and_embedded_dispatch", tmp_path / "home")
    assert observed["records"] == ["after import", "after embedded dispatch"]


def test_fresh_entry_prepares_before_dispatch_without_telemetry(tmp_path: Path) -> None:
    observed = run_probe("fresh_entry", tmp_path / "home")
    assert observed == {"records": [], "result": 0, "otel": []}


@pytest.mark.parametrize("role", ["gateway", "subprocess"])
def test_role_initialization_keeps_caller_sink_and_first_attribution(
    role: str, tmp_path: Path
) -> None:
    observed = run_probe("role_initialization", tmp_path / "home", role)
    assert observed["marker_count"] == 1
    assert observed["agent"] == (str(UUID(int=7)) if role == "subprocess" else "-")


@pytest.mark.parametrize("executable", ["console", "cli", "meiva_meta_harness.cli.main"])
def test_fresh_cli_executables_stay_quiet(executable: str, tmp_path: Path) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    home = tmp_path / "home"
    env["MEIVA_HOME"] = str(home)
    if executable == "console":
        argv = [str(_ROOT / ".venv/bin/meiva"), "--help"]
    elif executable == "cli":
        argv = [sys.executable, "-m", "meiva_meta_harness.cli", "--help"]
    else:
        argv = [sys.executable, "-m", "meiva_meta_harness.cli.main", "--help"]
    child = subprocess.run(  # noqa: S603 — fixed actual entry and help arguments
        argv,
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert "usage:" in child.stdout
    assert child.stderr == ""
    assert not (home / "logs").exists()


def test_no_agent_child_prepares_before_main_without_telemetry(tmp_path: Path) -> None:
    observed = run_probe("no_agent_child", tmp_path / "home")
    assert observed == {"records": [], "loaded": []}
