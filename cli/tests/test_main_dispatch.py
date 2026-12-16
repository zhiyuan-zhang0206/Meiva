"""`meiva` CLI top-level dispatch routing.

main() builds the argparse parser, parses argv, then calls `args.func(args)`
where `func` was bound at parser-build time via `set_defaults(func=...)`,
referring to the `_h_*` handler defined in its owning parser module. Each handler
lazy-imports the cmd_X impl; tests replace selected handlers on the real parser
bindings to record routing without invoking the real commands.
"""

from __future__ import annotations

import argparse
import functools
import os
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from base.clock.tests.fakes import system_clock
from base.host.env.dotenv_boot import LAUNCHER_PROFILE_ENV_KEY
from base.paths.tests.homes import point_home
from cli import main as _main
from cli import parsers as _parsers
from cli.commands.agents import parsers as _agents
from cli.commands.extensions.parsers import mcp as _mcp
from cli.commands.extensions.parsers import plugins as _plugins
from cli.commands.observability.tests.gateway_server import Reply, serving
from cli.database import OperatorEventPipeline, open_operator_database
from cli.database.runtime import CommandRuntime
from cli.database.tests.command_inputs import command_runtime as command_runtime
from cli.parsers import build_parser
from cli.parsers import firewall as _firewall
from cli.parsers import logs as _logs
from cli.parsers import pty as _pty


def _subparser_children(action: argparse.Action) -> dict[str, argparse.ArgumentParser] | None:
    """The name -> parser map of a subparsers action, or None for an ordinary
    `--flag choices=(...)` action (whose `.choices` is a plain tuple/list of
    values, not a dict). Checked structurally (every choice value is itself a
    parser) rather than by `isinstance(action, argparse._SubParsersAction)` —
    that private generic narrows to an unparameterized `Unknown`, which makes
    `tests/cli`'s pyright tier (`reportUnknownMemberType = "error"`) fail on the
    resulting `.choices` access."""
    choices = action.choices
    if not isinstance(choices, dict) or not choices:
        return None
    typed = cast("dict[str, object]", choices)
    if not all(isinstance(v, argparse.ArgumentParser) for v in typed.values()):
        return None
    return cast("dict[str, argparse.ArgumentParser]", typed)


def _iter_leaf_parsers(
    parser: argparse.ArgumentParser,
) -> list[argparse.ArgumentParser]:
    """Every parser in the tree with no subcommands of its own — the ones a
    dispatch actually lands on (every domain builder's `add_subparsers` call is
    `required=True`, so a group parser itself never carries its own `func`)."""
    subparsers_actions = [
        children for action in parser._actions if (children := _subparser_children(action))
    ]
    if not subparsers_actions:
        return [parser]
    leaves: list[argparse.ArgumentParser] = []
    seen: set[int] = set()
    for children in subparsers_actions:
        for child in children.values():
            if id(child) in seen:
                continue
            seen.add(id(child))
            leaves.extend(_iter_leaf_parsers(child))
    return leaves


def test_every_leaf_subcommand_binds_a_handler_from_its_parser_module() -> None:
    """Every leaf subcommand's `func` must be a callable defined in the
    owning parser module that built it — guards against a builder left
    pointing at a handler name that was renamed or removed (e.g. a stale
    `cli.main` re-export)."""
    leaves = _iter_leaf_parsers(build_parser())
    assert len(leaves) > 60, "sanity: the walk should reach the whole command surface"
    for leaf in leaves:
        func = leaf.get_default("func")
        assert callable(func), f"{leaf.prog!r} has no callable 'func' bound"
        module = getattr(func, "__module__", "")
        if leaf.prog.startswith(("meiva agents ", "meiva questions ")):
            assert module in {
                "cli.commands.agents.parsers",
                "cli.commands.agents.host_parsers",
            }, (leaf.prog, module)
        elif leaf.prog.startswith(
            ("meiva mcp ", "meiva memory ", "meiva packages ", "meiva plugins ", "meiva skill ")
        ):
            assert module.startswith("cli.commands.extensions.parsers."), (leaf.prog, module)
        else:
            assert module.startswith("cli.parsers."), (leaf.prog, module)


_CHILD = Path(__file__).with_name("bootstrap") / "child_main_dispatch.py"


def _run_isolated_program(
    scenario: str, tmp_path: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned probe.
        [sys.executable, "-B", str(_CHILD), scenario, *args],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_import_defers_cli_logging_until_dispatch(tmp_path: Path) -> None:
    """A settings-free entry can import the parser before choosing its path."""
    result = _run_isolated_program("defer_logging", tmp_path)
    assert result.returncode == 0, result.stderr


# Each top-level (and nested) meiva sub-command maps to a _h_* handler defined
# in its owning settings-free parser module.
_HANDLERS: tuple[tuple[list[str], types.ModuleType, str], ...] = (
    (["pty", "freeze", "--holder", "operator", "--reason", "cleanup"], _pty, "_h_pty_freeze"),
    (["pty", "status"], _pty, "_h_pty_status"),
    (["pty", "resume", "generation"], _pty, "_h_pty_resume"),
    (["firewall", "status"], _firewall, "_h_firewall_status"),
    (["firewall", "sync"], _firewall, "_h_firewall_sync"),
    (["plugins", "update"], _plugins, "_h_plugins_update"),
    (["plugins", "verify"], _plugins, "_h_plugins_verify"),
    (["agents", "ls"], _agents, "_h_agents_ls"),
    (["agents", "interrupt", "1", "-m", "stop"], _agents, "_h_agents_interrupt"),
    (["agents", "restart", "1", "-m", "restarting"], _agents, "_h_agents_restart"),
    (["agents", "send", "1", "hi", "--source", "user"], _agents, "h_agents_send"),
    (["memory", "search", "context"], _mcp, "h_memory_search"),
    (["logs", "retention"], _logs, "_h_logs_retention"),
    (["logs", "rotate"], _logs, "_h_logs_rotate"),
)


@pytest.mark.parametrize(("argv", "module", "handler_name"), _HANDLERS)
def test_dispatch_invokes_per_subcommand_handler(
    argv: list[str], module: types.ModuleType, handler_name: str, tmp_path: Path
) -> None:
    """Each sub-command routes to its `_h_*` handler with the parsed Namespace."""
    args = _main.parse_command_args(argv)
    raw_func: Callable[..., int] | functools.partial[int] = args.func
    bound = raw_func.func if isinstance(raw_func, functools.partial) else raw_func
    assert bound.__module__ == module.__name__
    assert bound.__name__ == handler_name

    captured: dict[str, argparse.Namespace] = {}

    def _fake(parsed: argparse.Namespace) -> int:
        captured["args"] = parsed
        return 42

    args.func = _fake
    rc = _main.dispatch_parsed(
        args,
        declared=tmp_path,
        producer_factory=lambda machine, home, command: OperatorEventPipeline.recording(
            machine=machine,
            home=home,
            now=system_clock().now,
            log_sinks=[],
            otlp_enabled=command.otlp_enabled,
            otlp_endpoint=command.otlp_endpoint,
            rng=command.rng,
        ),
        open_database=open_operator_database,
    )
    assert rc == 42
    assert captured["args"] is args


def test_cli_discards_an_inherited_process_profile() -> None:
    """The CLI always constructs the full settings domain set."""
    env = {"MEIVA_PROCESS_PROFILE": "agent"}
    _main.normalize_profile_env(env)
    assert "MEIVA_PROCESS_PROFILE" not in env
    assert env[LAUNCHER_PROFILE_ENV_KEY] == "agent"


def test_restart_handler_forwards_the_parsed_config_overlay(
    command_runtime: CommandRuntime,
) -> None:
    """The restart parser keeps the JSON string intact for its HTTP command."""
    args = _main.parse_command_args(
        ["agents", "restart", "8", "--config", '{"llm_model":"gpt-5.6-sol"}', "-m", "restarting"]
    )
    assert args.agent_id == 8
    assert args.config == '{"llm_model":"gpt-5.6-sol"}'
    assert args.source is None
    assert args.message == "restarting"
    with serving({("POST", "/api/agents/8/restart"): Reply(body={"status": "restarted"})}) as gw:
        command_runtime.config.set_field("gateway_url", gw.url)
        command_runtime.config.set_field("cluster_secret", "test-secret")
        args.runtime = command_runtime
        assert args.func(args) == 0
    assert [(req.method, req.target, req.body) for req in gw.requests] == [
        (
            "POST",
            "/api/agents/8/restart",
            {"config_overlay": {"llm_model": "gpt-5.6-sol"}, "message": "restarting"},
        )
    ]


def test_migrations_subcommand_removed() -> None:
    """`meiva migrations apply` is gone; argparse exits 2 on the unknown subcommand."""
    with pytest.raises(SystemExit):
        _parsers.parse_args(["migrations", "apply"])


@pytest.mark.parametrize(
    "argv",
    [
        ["cluster", "update", "--prepared", "/private/request.json"],
        ["cluster", "release", "status"],
        ["cluster", "pitr", "activate"],
    ],
)
def test_image_release_and_pitr_activation_verbs_are_removed(argv: list[str]) -> None:
    """The retained-image release and PITR-activation operator verbs no longer parse."""
    with pytest.raises(SystemExit) as exited:
        _parsers.parse_args(argv)

    assert exited.value.code == 2


def test_logs_retention_parser_accepts_the_public_flags() -> None:
    """The local-log cleanup contract is reachable at `meiva logs retention`."""
    args = _parsers.parse_args(
        ["logs", "retention", "--family-days", "gateway=31,ops=30", "--dry-run"]
    )

    assert args.family_days == {"gateway": 31, "ops": 30}
    assert args.dry_run is True


# meiva:note
# `logs maintenance` is the daily job's entry point and takes no flags: the policy it
# applies comes from MEIVA_LOG_FAMILY_DAYS, not from the command line, which is what lets
# the generated job command stay free of the operator's decision.
def test_logs_maintenance_parser_is_reachable_and_flagless() -> None:
    args = _parsers.parse_args(["logs", "maintenance"])

    assert args.logs_cmd == "maintenance"
    assert not hasattr(args, "family_days")


def test_logs_retention_parser_accepts_default_as_the_other_family() -> None:
    args = _parsers.parse_args(["logs", "retention", "--family-days", "agent=15,default=14"])

    assert args.family_days == {"agent": 15, "other": 14}


def test_logs_retention_parser_rejects_combined_age_modes() -> None:
    with pytest.raises(SystemExit):
        _parsers.parse_args(
            [
                "logs",
                "retention",
                "--older-than",
                "21",
                "--family-days",
                "agent=15",
            ]
        )


def test_logs_retention_parser_rejects_unknown_family() -> None:
    with pytest.raises(SystemExit):
        _parsers.parse_args(["logs", "retention", "--family-days", "restarter=4"])


def test_logs_retention_default_comes_from_observability_settings() -> None:
    from base.config.domains.observability.settings import ObservabilitySettings

    field = ObservabilitySettings.model_fields["log_retention_days"]
    configured = ObservabilitySettings(MEIVA_LOG_RETENTION_DAYS=23)

    assert field.alias == "MEIVA_LOG_RETENTION_DAYS"
    assert configured.log_retention_days == 23


def test_logs_retention_parser_rejects_non_positive_days() -> None:
    with pytest.raises(SystemExit):
        _parsers.parse_args(["logs", "retention", "--older-than", "0"])


def test_logs_retention_settings_reject_non_positive_environment_default() -> None:
    from pydantic import ValidationError

    from base.config.domains.observability.settings import ObservabilitySettings

    with pytest.raises(ValidationError):
        ObservabilitySettings(MEIVA_LOG_RETENTION_DAYS=0)


def test_logs_retention_help_explains_defaults_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        _parsers.parse_args(["logs", "retention", "--help"])

    assert exited.value.code == 0
    help_text = capsys.readouterr().out
    assert "14 days" in help_text
    assert "MEIVA_LOG_RETENTION_DAYS" in help_text
    assert "agent=15" in help_text
    assert "--older-than DAYS | --family-days" in help_text
    assert "without\n                        deleting" in help_text


@pytest.mark.parametrize("verb", ["status", "retire"])
def test_removed_backup_operation_custody_verbs_are_rejected(verb: str) -> None:
    with pytest.raises(SystemExit):
        _parsers.parse_args(["backup", "operations", verb])


@pytest.mark.parametrize(
    "argv",
    [
        ["pitr", "operations", "status"],
        ["pitr", "retention", "inspect"],
        ["pitr", "drill"],
        ["pitr", "multipart", "list"],
        ["pitr", "snapshot", "verify"],
    ],
)
def test_the_removed_wal_verbs_no_longer_parse(argv: list[str]) -> None:
    """The self-written PITR stack remains removed."""
    with pytest.raises(SystemExit) as exited:
        _parsers.parse_args(argv)

    assert exited.value.code == 2


# meiva:note
# The entry reads the home once and hands every owner the same resolved path: the command runtime
# and the producer name the home behind a symlink, and the directory is created owner-only.
def test_the_entry_resolves_a_symlinked_home_once_for_the_runtime_and_the_producer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = tmp_path.resolve() / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    declared = point_home(monkeypatch, link / "home")
    homes: list[Path] = []

    def _fake(args: argparse.Namespace) -> int:
        homes.append(args.runtime.home)
        return 0

    args = _main.parse_command_args(["pty", "status"])
    args.func = _fake
    assert (
        _main.dispatch_parsed(
            args,
            declared=declared,
            producer_factory=_main.operator_producer,
            open_database=open_operator_database,
        )
        == 0
    )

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

    args = _main.parse_command_args(["pty", "status"])
    args.func = _boom
    rc = _main.dispatch_parsed(
        args,
        declared=tmp_path,
        producer_factory=_main.operator_producer,
        open_database=open_operator_database,
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "MEIVA_DB_URL" in captured.err


# -- a foreign checkout: the entry no longer gates on the home's own checkout ------


def _owned_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home that carries its own `source` checkout, named by MEIVA_HOME. This
    checkout is not it."""
    home = tmp_path / ".meiva"
    (home / "source").mkdir(parents=True)
    return point_home(monkeypatch, home)


def test_foreign_checkout_is_admitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _owned_home(tmp_path, monkeypatch)
    assert _main.main(["pty", "status"]) == 0


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_foreign_checkout_may_still_ask_for_a_lone_help_flag(
    flag: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A lone `-h`/`--help` reaches argparse (which prints and exits 0) rather
    than the gate: no verb runs."""
    _owned_home(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as exc:
        _main.main([flag])

    assert exc.value.code == 0
    assert "source checkout" not in capsys.readouterr().err


def test_foreign_checkout_may_still_run_bare_meiva(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no argv the gate has no verb to refuse; argparse owns the usage error."""
    _owned_home(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as exc:
        _main.main([])

    assert exc.value.code == 2
    assert "source checkout" not in capsys.readouterr().err


@pytest.mark.parametrize("entry", ["package", "parser"])
def test_command_import_boundary_is_settings_free(entry: str, tmp_path: Path) -> None:
    """`cli.commands` is an empty package door: importing it does no import work
    of its own, so it must load no `cli.commands.*` submodule and pull in no
    `base.config` — Settings stays out of the boundary. The `parser` case
    additionally builds the real argparse tree and parses a real subcommand's
    args (without dispatching to its handler), since `cli.parsers` must stay
    just as settings-free while doing that. The `config` case imports the
    `meiva config` module, whose local repair path must also run without Settings."""
    result = _run_isolated_program("import_boundary", tmp_path, entry)
    assert result.returncode == 0, result.stderr


def test_help_keeps_service_database_admission_unchanged(
    tmp_path: Path,
) -> None:
    """Help preserves the service database gate and the operator handle's admission."""
    result = _run_isolated_program("help_admission", tmp_path)
    assert result.returncode == 0, result.stderr
