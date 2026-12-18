"""Prove the home-isolation sentinel detects a session fixture that leaks state.

The inner pytest run collects a synthetic leaking fixture followed by the real
home-isolation test. The cluster-secret assertion must fail in that process.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LEAKED = "mutated-sentinel-value"


def _write_leak_package(tmp_path: Path) -> Path:
    """A package whose conftest leaks the operator secret for the whole session."""
    pkg = tmp_path / "leaky_session"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "test_leak.py").write_text(
        "def test_placeholder():\n    assert True\n", encoding="utf-8"
    )
    (pkg / "conftest.py").write_text(
        "import os\n\n"
        "import pytest\n\n"
        "# A session fixture leaves the substituted value visible to later tests.\n"
        '@pytest.fixture(scope="session", autouse=True)\n'
        "def _leak_operator_secret():\n"
        '    os.environ["MEIVA_CLUSTER_SECRET"] = "mutated-sentinel-value"\n',
        encoding="utf-8",
    )
    return pkg


def test_trimmed_env_guard_sentinel_catches_a_leak(tmp_path: Path) -> None:
    leak_pkg = _write_leak_package(tmp_path)
    proc = subprocess.run(  # noqa: S603 — argv is our own venv python + fixed repo paths
        [
            sys.executable,
            "-m",
            "pytest",
            str(leak_pkg),
            "tests/harness/test_home_isolation.py",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        cwd=_REPO_ROOT,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,  # the leak must fail the inner run — that IS the assertion
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 1, (
        "the inner pytest must report a test failure for the simulated leak.\n" + combined[-2000:]
    )
    assert "test_cluster_secret_is_the_test_secret_not_the_real_one" in combined, (
        "the simulated leak was not caught by the cluster-secret sentinel:\n" + combined[-2000:]
    )
