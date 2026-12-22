"""Importing the SDK telemetry in a fresh interpreter stays light."""

import os
import subprocess
import sys
from pathlib import Path


def test_sdk_telemetry_cold_import_does_not_load_httpx(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 — fixed argv, this interpreter runs the child script
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("_sdk_cold_child.py")),
            "cold_import_loads_no_httpx",
        ],
        cwd=tmp_path,
        env={**os.environ, "MEIVA_HOME": str(tmp_path / "home")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
