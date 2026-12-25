"""`meiva` CLI top-level dispatch routing.

main() builds the argparse parser, parses argv, then calls `args.func(args)`
where `func` was bound at parser-build time via `set_defaults(func=...)`,
referring to the `_h_*` handler defined in its owning parser module. Each handler
lazy-imports the cmd_X impl; tests replace selected handlers on the real parser
bindings to record routing without invoking the real commands.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from base.host.boundary.options import attribute, options
from base.paths.tests.homes import point_home
from meiva_meta_harness.cli import main as _main
from meiva_meta_harness.cli import parsers as _parsers
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime


@dataclass(frozen=True)
class _RetentionOptions:
    family_days: dict[str, int]
    dry_run: bool


_CHILD = Path(__file__).with_name("bootstrap") / "child_main_dispatch.py"


def _run_isolated_program(
    scenario: str, tmp_path: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned probe.
        [sys.executable, "-B", str(_CHILD), scenario, *args],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_logs_retention_parser_accepts_the_public_flags() -> None:
    """The local-log cleanup contract is reachable at `meiva logs retention`."""
    args = _parsers.parse_args(
        ["logs", "retention", "--family-days", "gateway=31,ops=30", "--dry-run"]
    )

    parsed = options(args, _RetentionOptions)
    assert parsed.family_days == {"gateway": 31, "ops": 30}
    assert parsed.dry_run is True


def test_logs_retention_parser_rejects_unknown_family() -> None:
    with pytest.raises(SystemExit):
        _parsers.parse_args(["logs", "retention", "--family-days", "restarter=4"])


def test_logs_retention_parser_rejects_non_positive_days() -> None:
    with pytest.raises(SystemExit):
        _parsers.parse_args(["logs", "retention", "--older-than", "0"])


# meiva:note
# The entry reads the home once and hands every owner the same resolved path: the command runtime
# names the home behind a symlink, and the directory is created owner-only.
def test_the_entry_resolves_a_symlinked_home_once_for_the_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = tmp_path.resolve() / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    declared = point_home(monkeypatch, link / "home")
    homes: list[Path] = []

    def _fake(args: argparse.Namespace) -> int:
        homes.append(attribute(args, "runtime", CommandRuntime).home)
        return 0

    args = _main.parse_command_args(["logs", "rotate"])
    args.func = _fake
    assert _main.dispatch_parsed(args, declared=declared) == 0

    assert homes == [real / "home"]
    assert (real / "home").stat().st_mode & 0o777 == 0o700


def test_settings_load_failure_prints_env_template(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When a handler raises ValidationError (fresh host, no .env), main()
    prints a copy-paste env template instead of a raw traceback."""
    from pydantic import ValidationError

    err = ValidationError.from_exception_data(
        "Settings",
        [{"type": "missing", "loc": ("db_url",), "input": None}],  # type: ignore[list-item]  # pyright: ignore[reportArgumentType]
    )

    def _boom(_args: argparse.Namespace) -> int:
        raise err

    args = _main.parse_command_args(["logs", "rotate"])
    args.func = _boom
    rc = _main.dispatch_parsed(args, declared=tmp_path)
    captured = capsys.readouterr()
    assert rc == 1
    assert "MEIVA_DB_URL" in captured.err


def test_command_import_boundary_is_settings_free(tmp_path: Path) -> None:
    entry = "parser"
    """`meiva_meta_harness.cli.commands` is an empty package door: importing it does no import work
    of its own, so it must load no `meiva_meta_harness.cli.commands.*` submodule and pull in no
    `base.config` — Settings stays out of the boundary. The `parser` case
    additionally builds the real argparse tree and parses a real subcommand's
    args (without dispatching to its handler), since `meiva_meta_harness.cli.parsers` must stay
    just as settings-free while doing that. The `config` case imports the
    `meiva config` module, whose local repair path must also run without Settings."""
    result = _run_isolated_program("import_boundary", tmp_path, entry)
    assert result.returncode == 0, result.stderr
