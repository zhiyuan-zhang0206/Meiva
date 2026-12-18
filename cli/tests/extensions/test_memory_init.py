# meiva:note
# `meiva memory init`: the provisioning choice it takes from its flags and the handler that
# provisions the pool from them. The scaffold itself is proved in
# `meiva_builtins/features/memory/tests/scaffolding`.

from __future__ import annotations

from pathlib import Path

import pytest

from base.paths import vault_dir
from base.paths.tests.homes import unit_home as unit_home
from cli import parsers as _parsers
from cli.commands.extensions.parsers import mcp as _mcp
from cli.database.runtime import CommandRuntime
from cli.database.tests.command_inputs import command_runtime as command_runtime
from cli.database.tests.command_inputs import set_env


def test_the_retired_gateway_verbs_are_gone() -> None:
    for verb in ("search", "refresh"):
        with pytest.raises(SystemExit) as exited:
            _parsers.parse_args(["memory", verb])
        assert exited.value.code == 2


def test_remote_and_keep_local_are_one_choice() -> None:
    with pytest.raises(SystemExit) as exited:
        _parsers.parse_args(["memory", "init", "--keep-local", "--remote", "git@example:p.git"])
    assert exited.value.code == 2
    args = _parsers.parse_args(["memory", "init", "--remote", "git@example:p.git"])
    assert (args.keep_local, args.remote) == (False, "git@example:p.git")


def test_init_keep_local_provisions_the_local_pool(
    unit_home: Path, command_runtime: CommandRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _parsers.parse_args(["memory", "init", "--keep-local"])
    assert args.func is _mcp.h_memory_init
    args.runtime = command_runtime

    assert _mcp.h_memory_init(args) == 0

    assert (vault_dir(home=unit_home) / "memory" / "MEMORY.md").is_file()
    assert capsys.readouterr().out.splitlines()[-1] == "scaffolded: meiva_memory"


# meiva:note
# The environment no longer chooses: a `MEIVA_MEMORY_KEEP_LOCAL` the command's environment carries
# is ignored, and without a flag a new pool needs its remote.
def test_init_without_a_remote_or_keep_local_exits_1_and_says_why(
    unit_home: Path, command_runtime: CommandRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    set_env(command_runtime, "MEIVA_MEMORY_KEEP_LOCAL", "true")
    args = _parsers.parse_args(["memory", "init"])
    args.runtime = command_runtime

    assert _mcp.h_memory_init(args) == 1

    assert "--remote" in capsys.readouterr().err
    assert not vault_dir(home=unit_home).exists()
