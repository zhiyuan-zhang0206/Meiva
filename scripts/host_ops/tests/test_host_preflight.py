"""Prepare's `host preflight` renders every unit from the typed deploy owner and validates it."""

from __future__ import annotations

import json
import os
import plistlib
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.deploy_tools.plist import run_host_preflight
from meiva_meta_harness.host_deploy import LocalDeployConfig
from meiva_meta_harness.host_deploy.plist import render_unit_content

_HOST = "io.meiva.host.mini"
_OBJ = TypeAdapter(dict[str, object])
_STR = TypeAdapter(dict[str, str])


def _deploy(tmp_path: Path, *, embedding: bool = False) -> LocalDeployConfig:
    sidecars: dict[str, Any] = {}
    embedding_block: dict[str, Any] = {}
    if embedding:
        embedding_block = {
            "endpoint": "http://127.0.0.1:9379/v1/embeddings",
            "model": "/models/pinned.litertlm,gpu",
            "revision": "0" * 64,
        }
        sidecars = {
            "embeddinggemma": {
                "model_path": "/opt/model.litertlm",
                "device": "gpu",
                "cache_dir": str(tmp_path / "cache"),
                "max_input_length": 8192,
                "bind_host": "127.0.0.1",
                "port": 9379,
            },
            "memory-indexer": {
                "embedding_backend": "embeddinggemma",
                "memory_dir": str(tmp_path / "memory"),
                "health_port": 19530,
            },
            "memory-search": {
                "embedding_backend": "embeddinggemma",
                "data_dir": str(tmp_path / "memory-search"),
            },
        }
    document: dict[str, Any] = {
        "python_bin": str(Path(sys.executable)),
        "uv_bin": str(Path(sys.executable)),
        "node_bin": str(Path(sys.executable)),
        "pnpm_bin": str(Path(sys.executable)),
        "host_label": _HOST,
        "extra_path": "/deploy/bin:/usr/bin",
        "host": {"browser_session_db": str(tmp_path / "sessions.sqlite3")},
    }
    if embedding:
        document["embedding"] = embedding_block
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
    document: dict[str, Any] = {
        "node": "mini",
        "cluster": "c",
        "port": 8280,
        "local_token_file": str(home / "local-token"),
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
    out = tmp_path / "staged.plist"
    report = run_host_preflight(home, out, user_home=user_home, uid=os.geteuid())
    assert report["units"] == ["host"]
    parsed = _OBJ.validate_python(plistlib.loads(out.read_bytes()))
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
                "local_token_file": str(home / "local-token"),
                "deploy": _deploy(tmp_path).model_dump(mode="json"),
                "agents": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="'agents' is not a node bootstrap field"):
        _ = run_host_preflight(home, out, user_home=user_home, uid=os.geteuid())


def test_host_preflight_requires_credentials_file_and_renders_conditional_switch(
    tmp_path: Path,
) -> None:
    home, user_home = tmp_path / "host", tmp_path / "user"
    agents = user_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    home.mkdir()
    _write_config(home, _deploy(tmp_path, embedding=True))
    for kind in ("embeddinggemma", "memory-indexer", "memory-search"):
        _ = (agents / f"io.meiva.host.mini.sidecar.{kind}.plist").write_text(
            "<plist/>", encoding="utf-8"
        )
    out = tmp_path / "staged.plist"
    with pytest.raises(ValueError, match=r"credentials file named by host\.json does not exist"):
        _ = run_host_preflight(home, out, user_home=user_home, uid=os.geteuid())

    _credentials(home, text="MEIVA_EMBEDDINGGEMMA_API_KEY=secret\n")
    report = run_host_preflight(home, out, user_home=user_home, uid=os.geteuid())
    assert report["units"] == ["host", "embeddinggemma", "memory-indexer", "memory-search"]

    _credentials(home, text="GEMINI_API_KEY=secret\n")
    _ = run_host_preflight(home, out, user_home=user_home, uid=os.geteuid())


def test_host_preflight_rejects_missing_sidecar_values_and_interpreter(tmp_path: Path) -> None:
    home, user_home = tmp_path / "host", tmp_path / "user"
    agents = user_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    home.mkdir()
    _credentials(home)
    _write_config(home, _deploy(tmp_path))
    _ = (agents / "io.meiva.host.mini.sidecar.embeddinggemma.plist").write_text(
        "<plist/>", encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"deploy\.sidecars\.embeddinggemma"):
        _ = run_host_preflight(
            home, tmp_path / "staged.plist", user_home=user_home, uid=os.geteuid()
        )

    missing = tmp_path / "missing-python"
    document = _deploy(tmp_path).model_dump(mode="json")
    document["python_bin"] = str(missing)
    _ = (home / "host.json").write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": "c",
                "port": 8280,
                "local_token_file": str(home / "local-token"),
                "credentials_file": "credentials",
                "deploy": document,
            }
        ),
        encoding="utf-8",
    )
    _ = (agents / "io.meiva.host.mini.sidecar.embeddinggemma.plist").unlink()
    with pytest.raises(ValueError, match="not an executable file"):
        _ = run_host_preflight(
            home, tmp_path / "staged.plist", user_home=user_home, uid=os.geteuid()
        )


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
    _ = credentials.write_text(
        "MEIVA_EMBEDDINGGEMMA_API_KEY=fixture-secret\nGEMINI_API_KEY=fixture-secret\n",
        encoding="utf-8",
    )
    credentials.chmod(0o600)
    return make_unit_context(
        host_home=home,
        user_home=tmp_path / "user",
        config_path=home / "host.json",
        node="mini",
        deploy=_deploy(tmp_path, embedding=True).model_copy(
            update={"web_label": "io.meiva.web.mini", "meiva_home": tmp_path / "user-data"}
        ),
        agents_dir=tmp_path / "agents",
        credentials_file=credentials,
        credentials=HostCredentials(
            {"MEIVA_EMBEDDINGGEMMA_API_KEY": "fixture-secret", "GEMINI_API_KEY": "fixture-secret"}
        ),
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


def test_rendered_memory_units_share_search_and_embedding_coordinates(tmp_path: Path) -> None:
    import argparse

    from meiva.support.indexer_launch import parse_explicit_launch
    from meiva_meta_harness.agent_host.invocation.host_runtime.__main__ import build_arg_parser
    from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_bootstrap_config
    from meiva_meta_harness.derived.embeddinggemma.config import parse_args as parse_gemma_args
    from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config

    context = _render_context(tmp_path)
    host_args = _program_arguments_for_test(render_unit_content("host", context))
    parsed_host = build_arg_parser(exit_on_error=False).parse_args(host_args[2:])
    _write_config(context.host_home, context.deploy, memory_search_uri=context.memory_search_uri)
    host_config = read_bootstrap_config(parsed_host.config, home=parsed_host.home)
    gemma = _module_arguments_for_test(render_unit_content("embeddinggemma", context))
    parsed_gemma = parse_gemma_args(gemma)
    assert parsed_gemma.require_api_key is True
    indexer = _module_arguments_for_test(render_unit_content("memory-indexer", context))
    parsed_indexer = parse_explicit_launch(
        indexer, default_home=context.meiva_home, uid=os.geteuid()
    )
    assert parsed_indexer.home == context.meiva_home != context.host_home
    assert parsed_indexer.inputs.search_uri == host_config.memory_search_uri
    locator = parsed_indexer.inputs.embeddinggemma_config
    assert locator is not None
    assert locator.endpoint == parsed_host.embedding_endpoint
    assert locator.model == parsed_host.embedding_model == parsed_gemma.model
    assert locator.revision == parsed_host.embedding_revision == parsed_gemma.revision
    assert parsed_gemma.port == urlsplit(locator.endpoint).port
    search = _module_arguments_for_test(render_unit_content("memory-search", context))
    parsed_search = parse_explicit_config(search, default_home=context.meiva_home)
    assert parsed_search.home == context.meiva_home
    assert host_config.memory_search_uri is not None
    assert parsed_search.memory_search_port == urlsplit(host_config.memory_search_uri).port
    assert parsed_search.embedding_revision == locator.revision
    with pytest.raises((SystemExit, argparse.ArgumentError, ValueError)):
        _ = parse_explicit_config(["--port", "0"], default_home=context.meiva_home)


@pytest.mark.parametrize(
    "kind", ("host", "pty-sessions", "computer-mcp", "memory-search", "memory-indexer")
)
def test_unit_environment_separates_the_three_homes(tmp_path: Path, kind: str) -> None:
    context = _render_context(tmp_path)
    doc = _OBJ.validate_python(plistlib.loads(render_unit_content(kind, context)))
    env = _STR.validate_python(doc["EnvironmentVariables"])
    assert env["HOME"] == str(context.user_home)
    assert env["MEIVA_NODE_HOME"] == str(context.host_home)
    assert env["MEIVA_HOME"] == str(context.meiva_home)
