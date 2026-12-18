"""A host start's boot identity and stdio: the foreign-stdio refusal and the stderr rotation."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from services.agent_runner.agent_host.lifecycle.boot import (
    foreign_stdio_refusal,
)
from services.agent_runner.agent_host.lifecycle.stdio import regular_file_path

_CHILD = Path(__file__).with_name("stdio_child.py")
_SHA = "0" * 40


def _env() -> dict[str, str]:
    return {"PATH": os.defpath, "HOME": os.environ.get("HOME", "/")}


def test_a_regular_file_outside_the_home_is_refused() -> None:
    home = Path("/srv/host")
    inside = {"stdout": None, "stderr": home / "logs" / "agent-host.err.log"}
    assert foreign_stdio_refusal(inside, home) is None
    refusal = foreign_stdio_refusal(
        {"stdout": None, "stderr": Path("/srv/other/logs/agent-host.err.log")}, home
    )
    assert refusal is not None
    assert "/srv/other/logs/agent-host.err.log" in refusal
    assert str(home) in refusal
    assert foreign_stdio_refusal({"stdout": None, "stderr": None}, home) is None


def test_a_sibling_whose_name_extends_the_home_is_outside_it() -> None:
    refusal = foreign_stdio_refusal(
        {"stderr": Path("/srv/host-staging/err.log")}, Path("/srv/host")
    )
    assert refusal is not None


def test_only_a_regular_file_has_a_path(tmp_path: Path) -> None:
    target = tmp_path / "err.log"
    with target.open("w") as handle:
        assert regular_file_path(handle.fileno()) == target.resolve()
    read, write = os.pipe()
    try:
        assert regular_file_path(write) is None
    finally:
        os.close(read)
        os.close(write)
    with Path(os.devnull).open("w") as null:
        assert regular_file_path(null.fileno()) is None


@pytest.mark.parametrize("shared_stdout", [True, False])
def test_an_oversized_stderr_file_is_rotated_and_receives_later_writes(
    tmp_path: Path, shared_stdout: bool
) -> None:
    err = tmp_path / "agent-host.err.log"
    out = tmp_path / "agent-host.out.log"
    _ = (tmp_path / "agent-host.err.log.1").write_text("an older rotation\n")
    _ = err.write_text("x" * 2048 + "\n")
    with err.open("ab") as stderr, out.open("ab") as stdout:
        _ = subprocess.run(  # noqa: S603
            [sys.executable, str(_CHILD), "1024"],
            stdin=subprocess.DEVNULL,
            stdout=stderr if shared_stdout else stdout,
            stderr=stderr,
            env=_env(),
            timeout=60,
            check=True,
        )
    rotated = tmp_path / "agent-host.err.log.1"
    assert rotated.read_text() == "x" * 2048 + "\n"
    fresh = err.read_text()
    assert "stderr after rotation\n" in fresh
    assert f"rotated={rotated.resolve()}\n" in fresh
    assert ("stdout after rotation\n" in fresh) is shared_stdout
    assert ("stdout after rotation\n" in out.read_text()) is not shared_stdout


def test_a_stderr_file_within_the_limit_is_left_alone(tmp_path: Path) -> None:
    err = tmp_path / "agent-host.err.log"
    _ = err.write_text("small\n")
    with err.open("ab") as stderr:
        _ = subprocess.run(  # noqa: S603
            [sys.executable, str(_CHILD), "1024"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            env=_env(),
            timeout=60,
            check=True,
        )
    assert not (tmp_path / "agent-host.err.log.1").exists()
    assert err.read_text() == "small\nstderr after rotation\nrotated=None\n"
