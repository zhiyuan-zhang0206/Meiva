from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from base.host.boundary.options import options
from meiva_meta_harness.cli import main as _main
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime


@dataclass(frozen=True)
class _HandlerOptions:
    func: Callable[[argparse.Namespace], int]


def test_harness_status_runs_the_real_parser_handler(
    tmp_path: Path, command_runtime: CommandRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex", "agy"):
        binary = bin_dir / name
        _ = binary.write_text(
            "#!/bin/sh\nprintf '%s\\n' 'not logged in' >&2\nexit 1\n", encoding="utf-8"
        )
        binary.chmod(0o755)
    runtime = replace(
        command_runtime,
        host=replace(command_runtime.host, environ={"PATH": str(bin_dir)}),
    )
    args = _main.parse_command_args(["harness", "status"])
    args.runtime = runtime

    assert options(args, _HandlerOptions).func(args) == 0

    lines = capsys.readouterr().out.splitlines()
    assert (
        lines[0] == "meiva  [available]  built in  built-in runtime; needs no external CLI or login"
    )
    assert len(lines) == 4
