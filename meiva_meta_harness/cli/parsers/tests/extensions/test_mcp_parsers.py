import argparse
from collections.abc import Callable
from dataclasses import dataclass

import pytest

from base.host.boundary.options import options


@dataclass(frozen=True)
class _HandlerOptions:
    func: Callable[[argparse.Namespace], int]


def _add_args(*extra: str) -> argparse.Namespace:
    from meiva_meta_harness.cli.parsers import build_parser

    return build_parser().parse_args(["mcp", "add", "x", *extra])


def test_add_requires_exactly_one_spec_source(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        _add_args()
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "--json" in err and "--command" in err

    with pytest.raises(SystemExit) as raised:
        _add_args("--json", '{"command": "c"}', "--command", "c")
    assert raised.value.code == 2


def test_add_arg_or_env_without_command_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = _add_args("--json", '{"command": "c"}', "--env", "K=V")
    assert options(args, _HandlerOptions).func(args) == 2
    assert "--command" in capsys.readouterr().err
