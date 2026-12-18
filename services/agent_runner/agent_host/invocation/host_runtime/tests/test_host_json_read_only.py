"""The running Agent Host only reads `host.json`; no module in the package writes it.

One temporary exception: `capabilities/schedule_engine.py` drops the retired schedule keys on the
first start after the schedule engine switch; that writer is deleted once every host has started
that release.
"""

import ast
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from services.agent_runner.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    strip_host_json,
    strip_registry_entries,
)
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
    agent_entry_json,
    ensure_registry_schema,
)

from .birth_fixture import fixture_registry
from .registry_fixture import keep_only_the_bootstrap, legacy_home

_OBJECT = TypeAdapter(dict[str, object])
_PACKAGE = Path(__file__).resolve().parents[1]
_TEMPORARY_WRITER = "schedule_engine.py"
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
        if "tests" not in path.relative_to(_PACKAGE).parts and path.name != _TEMPORARY_WRITER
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
            "json_remove(entry_json, '$.placement') WHERE kind = 'configured'"
        )
    with pytest.raises(ValueError, match="placement"):
        _ = read_deploy_config(path, home=home)


def test_a_bootstrap_with_the_retired_schedule_section_loads_and_the_first_start_drops_it(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    legacy = home / "host.json"
    _ = legacy.write_text(
        '{"node": "mini", "machine_schedules": {"workspace": "/srv/old", "node_key_file": "k",'
        ' "script_digests": {"1": "a"}}, "agents": [{"agent": "x", "enable_schedules": true,'
        ' "schedule_script_digests": {}, "schedule_message_targets": {}, "other": 1}]}'
    )
    assert strip_host_json(legacy)
    assert _OBJECT.validate_json(legacy.read_bytes()) == {
        "node": "mini",
        "agents": [{"agent": "x", "other": 1}],
    }
    backup = legacy.with_name("host.json.pre-schedule-import")
    assert "machine_schedules" in backup.read_text(encoding="utf-8")
    assert not strip_host_json(legacy)
    document = host_json_document(
        b'{"node": "mini", "machine_schedules": {"workspace": "/srv/old"}}', home=home
    )
    assert "machine_schedules" not in document
    with pytest.raises(ValueError, match="not a node bootstrap field"):
        _ = host_json_document(b'{"node": "mini", "enable_schedules": true}', home=home)


def test_stored_registry_entries_lose_only_the_retired_approval_keys(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "host.db")) as conn:
        ensure_registry_schema(conn)
        for agent, body in (
            ("a", '{"agent":"a","enable_schedules":true,"schedule_script_digests":{"1":"b"}}'),
            ("b", '{"agent":"b","workspace":"/w"}'),
        ):
            _ = conn.execute(
                "INSERT INTO host_agent_registry (agent_uuid, kind, status, display_to_user, "
                "entry_json, position, created_at, updated_at) "
                "VALUES (?, 'configured', 'active', 1, ?, ?, 't0', 't0')",
                (agent, body, 1 if agent == "a" else 2),
            )
        assert strip_registry_entries(conn, recorded_at="t1") == 1
        rows = conn.execute(
            "SELECT agent_uuid, entry_json, updated_at FROM host_agent_registry ORDER BY position"
        ).fetchall()
    assert rows == [("a", '{"agent":"a"}', "t1"), ("b", '{"agent":"b","workspace":"/w"}', "t0")]


def test_retired_agent_settings_are_dropped_only_at_their_old_default() -> None:
    stored = '{"agent":"a","eval_isolation":false,"sdk_disable":[],"user_delivery_mode":"prefix"}'
    assert agent_entry_json(stored) == '{"agent":"a"}'
    assert agent_entry_json('{"agent":"a","user_delivery_mode":null}') == '{"agent":"a"}'
    for body, key in (
        ('{"agent":"a","sdk_disable":["agents"]}', "sdk_disable"),
        ('{"agent":"a","harness_skip_permissions":true}', "harness_skip_permissions"),
        ('{"agent":"a","user_delivery_mode":"naive"}', "user_delivery_mode"),
        ('{"agent":"a","eval_isolation":0}', "eval_isolation"),
    ):
        with pytest.raises(ValueError, match=key):
            _ = agent_entry_json(body)


def test_a_full_host_json_with_retired_keys_builds_the_node_config(tmp_path: Path) -> None:
    request, legacy = legacy_home(tmp_path.resolve(), agents=2, routes=0)
    document = _OBJECT.validate_json(request.config.read_bytes())
    entries = TypeAdapter(list[dict[str, object]]).validate_python(document["agents"])
    document["machine_schedules"] = {"workspace": str(request.home)}
    document["agents"] = [{**entry, "enable_schedules": True} for entry in entries]
    config = config_from_host_json(_OBJECT.dump_json(document), None, home=request.home)
    assert [entry.agent for entry in config.agents] == [entry.agent for entry in legacy.agents]
