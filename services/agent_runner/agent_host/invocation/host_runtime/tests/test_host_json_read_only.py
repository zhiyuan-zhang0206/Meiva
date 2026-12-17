"""The running Agent Host only reads `host.json`; `host_json_ops.py` alone writes it."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    NodeConfig,
    read_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_json import (
    HOST_BOOTSTRAP_FIELDS,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_json_ops import (
    shrink_host_json,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import (
    REGISTRY_FIELDS,
)

from .birth_fixture import fixture_registry
from .registry_fixture import legacy_home

_OBJECT = TypeAdapter(dict[str, object])
_PACKAGE = Path(__file__).resolve().parents[1]
_WRITER = "host_json_ops.py"
_MAIN_IMPORTS = Path(__file__).with_name("_host_main_imports.py")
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


def test_only_the_operator_module_writes_files_in_host_runtime() -> None:
    sources = [
        path
        for path in sorted(_PACKAGE.rglob("*.py"))
        if "tests" not in path.relative_to(_PACKAGE).parts and path.name != _WRITER
    ]
    assert sources
    assert [write for path in sources for write in _file_writes(path)] == []
    assert _file_writes(_PACKAGE / "registry" / _WRITER)


def test_the_host_process_does_not_load_the_host_json_writer() -> None:
    root = _PACKAGE.parents[4]
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(_MAIN_IMPORTS)],
        cwd=root,
        env=os.environ | {"PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    assert result.stdout.split(" ", 1)[1].strip() == "[]", result.stdout + result.stderr


def test_bootstrap_fields_and_registry_fields_partition_the_node_config() -> None:
    fields = set(NodeConfig.model_fields) - {"cluster_read"}
    assert set(HOST_BOOTSTRAP_FIELDS) | set(REGISTRY_FIELDS) == fields
    assert not set(HOST_BOOTSTRAP_FIELDS) & set(REGISTRY_FIELDS)


def test_shrink_omits_conventional_values_and_unknown_keys_fail_fast(tmp_path: Path) -> None:
    request, fixture = legacy_home(tmp_path, agents=1, routes=1)
    config = request.config
    legacy = fixture.model_copy(
        update={
            "port": DEFAULT_HOST_PORT,
            "local_token_file": default_local_token_file(request.home),
        }
    )
    _ = config.write_text(legacy.model_dump_json(exclude_unset=True), encoding="utf-8")
    _ = shrink_host_json(fixture_registry(request.home), config)
    bootstrap = config.read_text(encoding="utf-8")
    written = _OBJECT.validate_json(bootstrap)
    assert not {"port", "local_token_file", *REGISTRY_FIELDS} & written.keys()
    assert set(written) <= set(HOST_BOOTSTRAP_FIELDS)
    assert read_config(config, home=request.home) == legacy

    _ = config.write_text(bootstrap.replace('"node"', '"routes": [],\n  "node"', 1))
    with pytest.raises(ValueError, match=r"'routes' is not a node bootstrap field.*host\.db"):
        _ = read_config(config, home=request.home)
    _ = config.write_text(bootstrap.replace('"node"', '"owner": 1,\n  "node"', 1))
    with pytest.raises(ValueError, match="'owner' is not a node bootstrap field"):
        _ = read_config(config, home=request.home)
