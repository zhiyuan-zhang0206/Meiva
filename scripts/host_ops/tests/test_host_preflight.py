"""`host preflight` makes the unit of every service from `host.json` and checks it."""

from __future__ import annotations

import json
import os
import plistlib
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.deploy_tools.plist import run_host_preflight
from meiva_meta_harness.host_deploy import LocalDeployConfig
from meiva_meta_harness.host_deploy.plist import render_unit_content

_HOST = "meiva.host.mini"
_OBJ = TypeAdapter(dict[str, object])
_STR = TypeAdapter(dict[str, str])


def _deploy(tmp_path: Path, *, embedding: bool = False) -> LocalDeployConfig:
    sidecars: dict[str, object] = {}
    if embedding:
        sidecars = {
            "memory-indexer": {
                "memory_dir": str(tmp_path / "memory"),
                "health_port": 19530,
            },
            "memory-search": {
                "data_dir": str(tmp_path / "memory-search"),
            },
        }
    document: dict[str, object] = {
        "python_bin": str(Path(sys.executable)),
        "uv_bin": str(Path(sys.executable)),
        "node_bin": str(Path(sys.executable)),
        "pnpm_bin": str(Path(sys.executable)),
        "host_label": _HOST,
        "extra_path": "/deploy/bin:/usr/bin",
        "host": {"browser_session_db": str(tmp_path / "sessions.sqlite3")},
    }
    if embedding:
        document["sidecars"] = sidecars
    return LocalDeployConfig.model_validate_json(json.dumps(document))


def _write_config(
    home: Path,
    deploy: LocalDeployConfig,
    *,
    credentials_file: str | None = "credentials",
    memory_search_uri: str | None = None,
) -> Path:
    config = home / "host.json"
    document: dict[str, object] = {
        "node": "mini",
        "cluster": "c",
        "port": 8280,
        "deploy": deploy.model_dump(mode="json"),
    }
    if memory_search_uri is not None:
        document["memory_search_uri"] = memory_search_uri
    if credentials_file is not None:
        document["credentials_file"] = credentials_file
    _ = config.write_text(json.dumps(document), encoding="utf-8")
    return config


def _credentials(home: Path, *, text: str = "GEMINI_API_KEY=k\n") -> None:
    path = home / "credentials"
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def test_host_preflight_renders_the_host_plist_from_the_typed_deploy_owner(tmp_path: Path) -> None:
    home, user_home = tmp_path / "host", tmp_path / "user"
    home.mkdir()
    _write_config(home, _deploy(tmp_path), credentials_file=None)
    made = run_host_preflight(home, user_home=user_home, uid=os.geteuid())
    kinds = [unit.kind for unit in made.units]
    assert kinds == ["host", "browser", "computer-mcp", "mcp-daemon", "pty-sessions"]
    assert set(made.launchers) == {"node_entry.py", "web_entry.py"} and made.problems == {}
    parsed = _OBJ.validate_python(plistlib.loads(made.units[0].plist.encode()))
    assert parsed["Label"] == _HOST
    assert (parsed["KeepAlive"], parsed["RunAtLoad"], parsed["ThrottleInterval"]) == (
        True,
        True,
        5,
    )
    args = TypeAdapter(list[str]).validate_python(parsed["ProgramArguments"])
    assert args[:6] == [
        str(Path(sys.executable).parent.resolve() / Path(sys.executable).name),
        str((home / "bin" / "node_entry.py").resolve()),
        "--home",
        str(home.resolve()),
        "--config",
        str((home / "host.json").resolve()),
    ]
    assert args[args.index("--browser-port") + 1] == "8280"
    assert args[args.index("--browser-session-db") + 1] == str(
        (tmp_path / "sessions.sqlite3").resolve()
    )
    env = _STR.validate_python(parsed["EnvironmentVariables"])
    assert env["HOME"] == str(user_home.resolve())
    assert env["MEIVA_NODE_HOME"] == str(home.resolve())
    assert env["MEIVA_HOME"] == str((user_home / ".meiva").resolve())
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env

    _ = _write_config(home, _deploy(tmp_path)).write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": "c",
                "port": 8280,
                "deploy": _deploy(tmp_path).model_dump(mode="json"),
                "agents": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="'agents' is not a node bootstrap field"):
        _ = run_host_preflight(home, user_home=user_home, uid=os.geteuid())


def test_host_preflight_requires_credentials_file_and_renders_conditional_switch(
    tmp_path: Path,
) -> None:
    home, user_home = tmp_path / "host", tmp_path / "user"
    home.mkdir()
    _write_config(home, _deploy(tmp_path, embedding=True))
    with pytest.raises(ValueError, match=r"credentials file named by host\.json does not exist"):
        _ = run_host_preflight(home, user_home=user_home, uid=os.geteuid())

    _credentials(home, text="GEMINI_API_KEY=secret\n")
    made = run_host_preflight(home, user_home=user_home, uid=os.geteuid())
    assert [unit.kind for unit in made.units] == [
        "host",
        "browser",
        "computer-mcp",
        "mcp-daemon",
        "memory-indexer",
        "memory-search",
        "pty-sessions",
    ]


def test_host_preflight_rejects_a_missing_interpreter(tmp_path: Path) -> None:
    home, user_home = tmp_path / "host", tmp_path / "user"
    home.mkdir()
    _credentials(home)

    missing = tmp_path / "missing-python"
    document = _deploy(tmp_path).model_dump(mode="json")
    document["python_bin"] = str(missing)
    _ = (home / "host.json").write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": "c",
                "port": 8280,
                "credentials_file": "credentials",
                "deploy": document,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not an executable file"):
        _ = run_host_preflight(home, user_home=user_home, uid=os.geteuid())


def test_a_service_beside_the_host_that_cannot_run_is_named_and_the_others_are_made(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    home.mkdir()
    _write_config(home, _deploy(tmp_path, embedding=True), credentials_file=None)
    made = run_host_preflight(home, user_home=tmp_path / "user", uid=os.geteuid())
    assert "host" in [unit.kind for unit in made.units]
    (line,) = made.problem_lines()
    assert line.startswith("memory-indexer: ") and "requires host.json credentials_file" in line


def _program_arguments_for_test(raw: bytes) -> list[str]:
    return TypeAdapter(list[str]).validate_python(
        _OBJ.validate_python(plistlib.loads(raw))["ProgramArguments"]
    )


def _module_arguments_for_test(raw: bytes) -> list[str]:
    args = _program_arguments_for_test(raw)
    return args[args.index("--") + 1 :]


def _render_context(tmp_path: Path):
    from meiva.support.credentials import HostCredentials
    from meiva_meta_harness.host_deploy.plist import make_unit_context

    home = tmp_path / "host"
    home.mkdir(parents=True, exist_ok=True)
    credentials = home / "credentials"
    _ = credentials.write_text("GEMINI_API_KEY=fixture-secret\n", encoding="utf-8")
    credentials.chmod(0o600)
    return make_unit_context(
        host_home=home,
        user_home=tmp_path / "user",
        config_path=home / "host.json",
        node="mini",
        deploy=_deploy(tmp_path, embedding=True).model_copy(
            update={"web_label": "meiva.web.mini", "meiva_home": tmp_path / "user-data"}
        ),
        agents_dir=tmp_path / "agents",
        credentials_file=credentials,
        credentials=HostCredentials({"GEMINI_API_KEY": "fixture-secret"}),
        memory_search_uri="http://127.0.0.1:21191",
    )


def test_web_and_desktop_unit_argv_parse_with_the_real_daemons(tmp_path: Path) -> None:
    import argparse

    from meiva_meta_harness.desktop.browser.daemon import parse_args as parse_browser_args
    from meiva_meta_harness.desktop.computer.mcp_daemon import parse_args as parse_computer_args
    from meiva_meta_harness.entrypoints.web_entry import build_parser as build_web_parser
    from meiva_meta_harness.pty_sessions.daemon import parse_args as parse_pty_args

    context = _render_context(tmp_path)
    web_args = _program_arguments_for_test(render_unit_content("web", context))
    _ = build_web_parser().parse_args(web_args[2:])
    _ = parse_browser_args(_module_arguments_for_test(render_unit_content("browser", context)))
    _ = parse_computer_args(
        _module_arguments_for_test(render_unit_content("computer-mcp", context))
    )
    parse_pty_args(_module_arguments_for_test(render_unit_content("pty-sessions", context)))
    with pytest.raises((SystemExit, argparse.ArgumentError, ValueError)):
        _ = parse_browser_args([])


def test_rendered_memory_units_share_search_coordinates(tmp_path: Path) -> None:
    import argparse

    from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_bootstrap_config
    from meiva_meta_harness.agent_host.invocation.host_runtime.serve.launch_args import (
        build_arg_parser,
    )
    from meiva_meta_harness.derived.memory_indexer.cli import parse_explicit_launch
    from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config

    context = _render_context(tmp_path)
    host_args = _program_arguments_for_test(render_unit_content("host", context))
    parsed_host = build_arg_parser(exit_on_error=False).parse_args(host_args[2:])
    parsed_host_fields: dict[str, object] = vars(parsed_host)
    parsed_config = parsed_host_fields["config"]
    parsed_home = parsed_host_fields["home"]
    assert isinstance(parsed_config, Path)
    assert isinstance(parsed_home, Path)
    _write_config(context.host_home, context.deploy, memory_search_uri=context.memory_search_uri)
    host_config = read_bootstrap_config(parsed_config, home=parsed_home)
    indexer = _module_arguments_for_test(render_unit_content("memory-indexer", context))
    parsed_indexer = parse_explicit_launch(
        indexer, default_home=context.meiva_home, uid=os.geteuid()
    )
    assert parsed_indexer.home == context.meiva_home != context.host_home
    assert parsed_indexer.inputs.search_uri == host_config.memory_search_uri
    assert parsed_indexer.inputs.api_key == "fixture-secret"
    search = _module_arguments_for_test(render_unit_content("memory-search", context))
    parsed_search = parse_explicit_config(search, default_home=context.meiva_home)
    assert parsed_search.home == context.meiva_home
    assert host_config.memory_search_uri is not None
    assert parsed_search.memory_search_port == urlsplit(host_config.memory_search_uri).port
    assert parsed_search.require_api_key is True
    assert parsed_search.credentials_file == context.credentials_file
    with pytest.raises((SystemExit, argparse.ArgumentError, ValueError)):
        _ = parse_explicit_config(["--port", "0"], default_home=context.meiva_home)


@pytest.mark.parametrize("kind", ("host", "memory-search"))
def test_unit_environment_separates_the_three_homes(tmp_path: Path, kind: str) -> None:
    context = _render_context(tmp_path)
    doc = _OBJ.validate_python(plistlib.loads(render_unit_content(kind, context)))
    env = _STR.validate_python(doc["EnvironmentVariables"])
    assert env["HOME"] == str(context.user_home)
    assert env["MEIVA_NODE_HOME"] == str(context.host_home)
    assert env["MEIVA_HOME"] == str(context.meiva_home)
