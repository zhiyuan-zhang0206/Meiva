# meiva:note
# A package source a person types: the parser places a leading `~` against the home this invocation
# read, and refuses a `~someone/...` spelling instead of resolving it through the password database
# (the rule `base.paths.expand.expand_home` owns).

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from base.host.boundary.options import options
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime


@dataclass(frozen=True)
class _HandlerOptions:
    func: Callable[[argparse.Namespace], int]


# meiva:note
# Every verb that takes a skill path answers a `~account` spelling the same way: a line on
# stderr and exit 1, never an expansion through the password database.
def test_another_users_home_in_the_source_is_refused(
    capsys: pytest.CaptureFixture[str], command_runtime: CommandRuntime
) -> None:
    verb = "skill scan"
    from meiva_meta_harness.cli.parsers import build_parser

    args = build_parser().parse_args([*verb.split(), "~someone/src"])
    args.runtime = replace(
        command_runtime, session=replace(command_runtime.session, user_home=Path("/home/user"))
    )

    assert options(args, _HandlerOptions).func(args) == 1
    assert "names another user's home" in capsys.readouterr().err
