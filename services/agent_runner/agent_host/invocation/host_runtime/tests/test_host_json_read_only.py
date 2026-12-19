"""The running Agent Host only reads `host.json`; no module in the package writes it."""

import ast
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from services.agent_runner.agent_host.invocation.host_runtime.config import (
    NodeConfig,
    config_from_host_json,
    read_config,
    read_deploy_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_json import (
    HOST_BOOTSTRAP_FIELDS,
    host_json_document,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import (
    REGISTRY_FIELDS,
)

from .birth_fixture import fixture_registry
from .registry_fixture import keep_only_the_bootstrap, legacy_home

_OBJECT = TypeAdapter(dict[str, object])
_PACKAGE = Path(__file__).resolve().parents[1]
_FILE_WRITES = frozenset(
    {"write_text", "write_bytes", "write_text_atomic", "copy2", "copyfile", "copytree", "rmtree"}
)


def _file_writes(path: Path) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        name = function.attr if isinstance(function, ast.Attribute) else None
        if isinstance(function, ast.Name):
            name = function.id
        is_os_replace = (
            isinstance(function, ast.Attribute)
            and function.attr in {"replace", "rename"}
            and isinstance(function.value, ast.Name)
            and function.value.id == "os"
        )
        if name in _FILE_WRITES or is_os_replace:
            found.append(f"{path.relative_to(_PACKAGE)}:{node.lineno} {name}")
    return found


def test_no_module_writes_files_in_host_runtime() -> None:
    sources = [
        path
        for path in sorted(_PACKAGE.rglob("*.py"))
        if "tests" not in path.relative_to(_PACKAGE).parts
    ]
    assert sources
    assert [write for path in sources for write in _file_writes(path)] == []


def test_bootstrap_fields_and_registry_fields_partition_the_node_config() -> None:
    fields = set(NodeConfig.model_fields) - {"cluster_read"}
    assert set(HOST_BOOTSTRAP_FIELDS) | set(REGISTRY_FIELDS) == fields
    assert not set(HOST_BOOTSTRAP_FIELDS) & set(REGISTRY_FIELDS)


def test_unknown_and_roster_keys_of_a_bootstrap_fail_fast(tmp_path: Path) -> None:
    request, fixture = legacy_home(tmp_path, agents=1, routes=1)
    config = request.config
    _ = keep_only_the_bootstrap(fixture_registry(request.home), config)
    bootstrap = config.read_text(encoding="utf-8")
    assert read_config(config, home=request.home) == fixture
    assert set(_OBJECT.validate_json(bootstrap)) <= set(HOST_BOOTSTRAP_FIELDS)

    _ = config.write_text(bootstrap.replace('"node"', '"routes": [],\n  "node"', 1))
    with pytest.raises(ValueError, match=r"'routes' is not a node bootstrap field.*host\.db"):
        _ = read_config(config, home=request.home)
    _ = config.write_text(bootstrap.replace('"node"', '"owner": 1,\n  "node"', 1))
    with pytest.raises(ValueError, match="'owner' is not a node bootstrap field"):
        _ = read_config(config, home=request.home)


def test_deploy_reads_imported_roster_structure_without_agent_settings(tmp_path: Path) -> None:
    request, expected = legacy_home(tmp_path, agents=1, routes=1)
    home, path = request.home, request.config
    _ = keep_only_the_bootstrap(fixture_registry(home), path)

    with closing(sqlite3.connect(home / "state" / "host.db")) as conn, conn:
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = "
            "json_set(entry_json, '$.reasoning_effort', 'retired') WHERE kind = 'configured'"
        )
    assert [entry.agent for entry in read_deploy_config(path, home=home).agents] == [
        entry.agent for entry in expected.agents
    ]
    with pytest.raises(ValueError, match="unknown host harness reasoning effort"):
        _ = read_config(path, home=home)

    with closing(sqlite3.connect(home / "state" / "host.db")) as conn, conn:
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = "
            "json_set(entry_json, '$.unknown_setting', 1) WHERE kind = 'configured'"
        )
    assert [entry.agent for entry in read_deploy_config(path, home=home).agents] == [
        entry.agent for entry in expected.agents
    ]
    with pytest.raises(ValueError, match="unknown_setting"):
        _ = read_config(path, home=home)


def test_a_bootstrap_key_outside_the_closed_set_fails_fast(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    with pytest.raises(ValueError, match="not a node bootstrap field"):
        _ = host_json_document(b'{"node": "mini", "machine_schedules": {}}', home=home)


def test_a_full_host_json_builds_the_node_config(tmp_path: Path) -> None:
    request, expected = legacy_home(tmp_path.resolve(), agents=2, routes=0)
    config = config_from_host_json(request.config.read_bytes(), None, home=request.home)
    assert [entry.agent for entry in config.agents] == [entry.agent for entry in expected.agents]
