# meiva:note
# `meiva memory init`: the facts it reads from the command's environment and the handler that
# provisions the pool from them. The scaffold itself is proved in
# `meiva_builtins/features/memory/tests/scaffolding`.

from __future__ import annotations

from pathlib import Path

import pytest

from base.paths import vault_dir
from base.paths.tests.homes import unit_home as unit_home
from cli import parsers as _parsers
from cli.commands.extensions.memory import scaffold_facts
from cli.commands.extensions.parsers import mcp as _mcp
from cli.database.runtime import CommandRuntime
from cli.database.tests.command_inputs import command_runtime as command_runtime
from cli.database.tests.command_inputs import set_env


def test_the_facts_are_the_two_memory_settings_of_the_environment_and_the_home(
    tmp_path: Path,
) -> None:
    facts = scaffold_facts(
        {"MEIVA_MEMORY_KEEP_LOCAL": "true", "MEIVA_MEMORY_REMOTE": "git@example:pool.git"},
        home=tmp_path,
    )
    assert (facts.home, facts.memory_keep_local, facts.memory_remote) == (
        tmp_path,
        True,
        "git@example:pool.git",
    )


def test_unset_settings_mean_a_remote_backed_pool_with_no_remote(tmp_path: Path) -> None:
    facts = scaffold_facts({}, home=tmp_path)
    assert (facts.memory_keep_local, facts.memory_remote) == (False, "")


def test_a_keep_local_value_that_is_not_a_boolean_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="MEIVA_MEMORY_KEEP_LOCAL"):
        scaffold_facts({"MEIVA_MEMORY_KEEP_LOCAL": "maybe"}, home=tmp_path)


def test_the_retired_gateway_verbs_are_gone() -> None:
    for verb in ("search", "refresh"):
        with pytest.raises(SystemExit) as exited:
            _parsers.parse_args(["memory", verb])
        assert exited.value.code == 2


def test_init_provisions_the_local_pool_the_environment_asks_for(
    unit_home: Path, command_runtime: CommandRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    set_env(command_runtime, "MEIVA_MEMORY_KEEP_LOCAL", "true")
    args = _parsers.parse_args(["memory", "init"])
    assert args.func is _mcp.h_memory_init
    args.runtime = command_runtime

    assert _mcp.h_memory_init(args) == 0

    assert (vault_dir(home=unit_home) / "memory" / "MEMORY.md").is_file()
    assert capsys.readouterr().out.splitlines()[-1] == "scaffolded: meiva_memory"


def test_init_without_a_remote_or_keep_local_exits_1_and_says_why(
    unit_home: Path, command_runtime: CommandRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _parsers.parse_args(["memory", "init"])
    args.runtime = command_runtime

    assert _mcp.h_memory_init(args) == 1

    assert "MEIVA_MEMORY_REMOTE" in capsys.readouterr().err
    assert not vault_dir(home=unit_home).exists()
