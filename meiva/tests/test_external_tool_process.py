# meiva:note
# The shell of an external harness: a fresh interpreter that holds the Host SDK socket and binds no
# context. Its help leaves out the two members that act on a context window the Meiva Harness
# owns, and calling them is refused. A bare interpreter without the socket keeps the full help.
# meiva:link meiva/self/README.md

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import meiva

_REPO_ROOT = Path(meiva.__file__).resolve().parents[1]
_PROBE = Path(__file__).with_name("external_shell_probe.py")


def _run(home: Path, **facts: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-B", "-X", "utf8", str(_PROBE), str(_REPO_ROOT)],
        env={**env, "MEIVA_HOME": str(home), **facts},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    return proc.stdout


def test_an_external_harness_shell_has_neither_attach_nor_compact(tmp_path: Path) -> None:
    printed = _run(tmp_path, MEIVA_HOST_SDK_SOCKET=str(tmp_path / "host.sock"))

    assert "def restart(" in printed
    assert "def attach(" not in printed
    assert "def compact(" not in printed
    refusals = [line for line in printed.splitlines() if line.startswith("REFUSED")]
    assert len(refusals) == 2
    assert all("only supported on the Meiva Harness" in line for line in refusals)


def test_a_bare_interpreter_keeps_the_full_help(tmp_path: Path) -> None:
    printed = _run(tmp_path)

    assert "def attach(" in printed
    assert "def compact(" in printed
