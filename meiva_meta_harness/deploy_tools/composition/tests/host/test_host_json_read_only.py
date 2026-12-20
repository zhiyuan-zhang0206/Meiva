"""The running Agent Host only reads `host.json`; no module in the package writes it."""

import ast
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    HostConfig,
    NodeConfig,
    read_bootstrap_config,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_json import (
    HOST_BOOTSTRAP_FIELDS,
    host_json_document,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.registry_fixture import seeded_home

_OBJECT = TypeAdapter(dict[str, object])
_PACKAGE = Path(__file__).resolve().parents[4] / "agent_host/invocation/host_runtime"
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


def test_node_config_is_only_the_closed_host_bootstrap() -> None:
    assert set(NodeConfig.model_fields) | {"peer"} == set(HOST_BOOTSTRAP_FIELDS)
    assert set(HostConfig.model_fields) - set(NodeConfig.model_fields) == {
        "agent_numbering",
        "agents",
        "routes",
        "legacy_aliases",
    }


def test_unknown_and_roster_keys_of_a_bootstrap_fail_fast(tmp_path: Path) -> None:
    request, fixture = seeded_home(tmp_path, agents=1, routes=1)
    config = request.config
    bootstrap = config.read_text(encoding="utf-8")
    assert read_config(config, home=request.home) == fixture
    assert set(_OBJECT.validate_json(bootstrap)) <= set(HOST_BOOTSTRAP_FIELDS)

    _ = config.write_text(bootstrap.replace('"node"', '"routes": [],\n  "node"', 1))
    with pytest.raises(ValueError, match=r"'routes' is not a node bootstrap field.*host\.db"):
        _ = read_config(config, home=request.home)
    _ = config.write_text(bootstrap.replace('"node"', '"agents": [],\n  "node"', 1))
    with pytest.raises(ValueError, match=r"'agents' is not a node bootstrap field"):
        _ = read_config(config, home=request.home)
    _ = config.write_text(bootstrap.replace('"node"', '"owner": 1,\n  "node"', 1))
    with pytest.raises(ValueError, match="'owner' is not a node bootstrap field"):
        _ = read_config(config, home=request.home)


def test_deploy_bootstrap_reader_is_strict_and_does_not_carry_the_roster(tmp_path: Path) -> None:
    request, _expected = seeded_home(tmp_path, agents=1, routes=1)
    home, path = request.home, request.config
    node = read_bootstrap_config(path, home=home)
    assert node.node == "mini"
    assert not hasattr(node, "agents")
    _ = path.write_text(path.read_text().replace('"node"', '"routes": [],\n  "node"', 1))
    with pytest.raises(ValueError, match="'routes' is not a node bootstrap field"):
        _ = read_bootstrap_config(path, home=home)


def test_a_bootstrap_key_outside_the_closed_set_fails_fast(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    with pytest.raises(ValueError, match="not a node bootstrap field"):
        _ = host_json_document(b'{"node": "mini", "machine_schedules": {}}', home=home)


def test_a_full_host_json_is_not_a_configuration_shape(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    with pytest.raises(ValueError, match="'agents' is not a node bootstrap field"):
        _ = host_json_document(
            b'{"node": "mini", "cluster": "c", "agents": [], "port": 6101}',
            home=home,
        )


def test_bootstrap_without_a_seeded_registry_fails_fast(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    config = home / "host.json"
    _ = config.write_text(
        '{"node": "mini", "cluster": "c", "port": 6101, "local_token_file": "/x/token"}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no Agent registry"):
        _ = read_config(config, home=home)
