import asyncio
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    configure_birth,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    NodeConfig,
    RouteConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import provision
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    route_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.seed import seed_registry
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import (
    RegistryConflictError,
    read_archived_parents,
    read_stored_registry,
    replace_documents,
    upsert_rows,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_writer,
    fixture_registry,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.registry_fixture import seeded_home
from meiva_meta_harness.domain.peer_contract.legacy_aliases import index_legacy_aliases
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering
from meiva_meta_harness.host_deploy import AgentRegistryMissingError, read_active_agent_ids
from meiva_meta_harness.storage.schemas.host import HOST_DB

_OBJECT = TypeAdapter(dict[str, object])
_CHILD = UUID("0190a000-0000-7000-8000-000000000007")
_OFFLINE = UUID("0190a000-0000-7000-8000-000000000008")


def _aliases(config: HostConfig) -> dict[int, UUID]:
    entries = config.legacy_aliases
    assert entries is not None
    return dict(index_legacy_aliases(entries).by_alias)


def _write_bootstrap(path: Path, config: HostConfig) -> None:
    bootstrap = config.model_dump_json(include=set(NodeConfig.model_fields))
    _ = path.write_text(bootstrap, encoding="utf-8")


def test_archived_lineage_is_outside_the_registry_documents_read_by_older_hosts(
    tmp_path: Path,
) -> None:
    request, legacy = seeded_home(tmp_path, agents=2, routes=1)
    registry = fixture_registry(request.home)
    parents = {str(_CHILD): str(legacy.agents[0].agent)}
    assert read_archived_parents(registry.database, timeout_s=2) == {}
    with registry.write() as conn:
        _ = conn.execute(
            "INSERT INTO host_registry_documents (name, body_json, updated_at) VALUES (?, ?, ?)",
            ("archived_agent_parents", json.dumps(parents), registry.recorded_at()),
        )

    assert read_config(request.config, home=request.home) == legacy
    assert read_archived_parents(registry.database, timeout_s=2) == {_CHILD: legacy.agents[0].agent}


def test_a_thousand_agent_home_keeps_roster_and_aliases_without_the_roster_in_host_json(
    tmp_path: Path,
) -> None:
    request, legacy = seeded_home(tmp_path, agents=1000, routes=2000)
    assert request.config.stat().st_size < 2048
    assert (
        not {"agents", "routes", "agent_numbering", "legacy_aliases"}
        & _OBJECT.validate_json(request.config.read_bytes()).keys()
    )
    migrated = read_config(request.config, home=request.home)
    assert migrated == legacy
    assert _aliases(migrated) == _aliases(legacy)


def test_seed_registry_prepares_a_fresh_node(tmp_path: Path) -> None:
    home = (tmp_path / "fresh").resolve()
    home.mkdir()
    config = home / "host.json"
    raw = json.dumps(
        {
            "node": "mini",
            "cluster": CLUSTER,
            "claude": "/usr/bin/false",
            "port": 6101,
        }
    ).encode()
    _ = config.write_bytes(raw)

    assert seed_registry(home, config, darwin=False) == home
    stored = read_stored_registry(home / "state" / "host.db")
    assert stored is not None and stored.source_sha256 == sha256(raw).hexdigest()
    node = read_config(config, home=home)
    assert node.agents == [] and node.routes == []
    assert config.read_bytes() == raw
    with pytest.raises(RegistryConflictError, match="already seeded"):
        _ = seed_registry(home, config, darwin=False)


def test_seed_registry_accepts_a_fresh_node_seed_document(tmp_path: Path) -> None:
    home = (tmp_path / "fresh").resolve()
    home.mkdir()
    workspace = home / "workspace"
    workspace.mkdir()
    config = home / "host.json"
    _ = config.write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": CLUSTER,
                "claude": "/usr/bin/false",
                "port": 6101,
            }
        ),
        encoding="utf-8",
    )
    seed = home / "seed.json"
    _ = seed.write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "agent": str(_OFFLINE),
                        "host_node": "mini",
                        "workspace": str(workspace),
                        "activate": True,
                    }
                ],
                "routes": [],
                "agent_numbering": AgentNumbering("a" * 64, 100, (("mini", 0),)).wire_fields(),
                "legacy_aliases": [{"alias": 42, "agent": str(_OFFLINE)}],
            }
        ),
        encoding="utf-8",
    )
    assert seed_registry(home, config, darwin=False, seed=seed) == home
    node = read_config(config, home=home)
    assert [entry.agent for entry in node.agents] == [_OFFLINE]
    assert node.agent_numbering == AgentNumbering("a" * 64, 100, (("mini", 0),))
    assert _aliases(node) == {42: _OFFLINE}


def test_seed_registry_rejects_unknown_seed_keys(tmp_path: Path) -> None:
    home = (tmp_path / "fresh").resolve()
    home.mkdir()
    config = home / "host.json"
    _ = config.write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": CLUSTER,
                "claude": "/usr/bin/false",
                "port": 6101,
            }
        ),
        encoding="utf-8",
    )
    seed = home / "seed.json"
    _ = seed.write_text('{"owner": "old"}', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown registry seed keys"):
        _ = seed_registry(home, config, darwin=False, seed=seed)
    assert read_stored_registry(home / "state" / "host.db") is None


def test_fresh_node_birth_seeds_the_registry_and_writes_only_host_db(tmp_path: Path) -> None:
    home = (tmp_path / "fresh").resolve()
    home.mkdir()
    root = home / "workspaces"
    root.mkdir()
    config = home / "host.json"
    raw = json.dumps(
        {
            "node": "mini",
            "cluster": CLUSTER,
            "claude": "/usr/bin/false",
            "port": 6101,
        }
    ).encode()
    _ = config.write_bytes(raw)
    request = BirthRequest(home, config, root, None)
    receipt = configure_birth(
        request,
        allocate_agent=lambda: _OFFLINE,
        registry=fixture_registry(home),
    )
    assert config.read_bytes() == raw
    assert read_stored_registry(home / "state" / "host.db") is not None
    node = read_config(config, home=home)
    assert [entry.agent for entry in node.agents] == [_OFFLINE]
    assert receipt.route.agent == _OFFLINE


def test_offline_birth_writes_only_host_db(tmp_path: Path) -> None:
    request, legacy = seeded_home(tmp_path, agents=2, routes=1)
    registry = fixture_registry(request.home)
    bootstrap = request.config.read_bytes()
    receipt = configure_birth(request, allocate_agent=lambda: _OFFLINE, registry=registry)
    assert request.config.read_bytes() == bootstrap
    assert not (request.home / "state" / "births").exists()
    config = read_config(request.config, home=request.home)
    assert config.agents[:-1] == legacy.agents
    assert config.agents[-1].agent == receipt.route.agent == _OFFLINE
    active = provision(
        birth_writer(request, config), config, home=request.home, user_home=request.home
    ).local_agents
    assert _OFFLINE in active


def test_deployer_reads_the_active_agents_from_the_registry(tmp_path: Path) -> None:
    request, legacy = seeded_home(tmp_path, agents=4, routes=2, active=2)
    expected = tuple(str(entry.agent) for entry in legacy.agents if entry.activate)
    assert len(expected) == 3
    assert read_active_agent_ids(request.home) == expected
    registry = fixture_registry(request.home)
    _ = configure_birth(request, allocate_agent=lambda: _OFFLINE, registry=registry)
    assert read_active_agent_ids(request.home) == (*expected, str(_OFFLINE))

    (request.home / "state" / "host.db").unlink()
    with pytest.raises(AgentRegistryMissingError, match="has no Agent registry"):
        _ = read_active_agent_ids(request.home)


def _managed_state(request: BirthRequest, tmp_path: Path) -> HostConfig:
    workspace = tmp_path / "child-workspaces"
    workspace.mkdir(mode=0o700)
    executable = Path("/usr/bin/false").resolve()
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    config = read_config(request.config, home=request.home).model_copy(
        update={
            "agent_numbering": numbering,
            "legacy_aliases": None,
            "claude": executable,
            "workspace_root": workspace,
            "enable_sdk": True,
        }
    )
    _write_bootstrap(request.config, config)
    registry = fixture_registry(request.home)
    with registry.write() as conn:
        replace_documents(
            conn,
            {
                "agent_numbering": TypeAdapter(object).dump_json(numbering.wire_fields()).decode(),
                "legacy_aliases": None,
            },
            recorded_at=registry.recorded_at(),
        )
    return config


async def test_managed_birth_writes_only_host_db(
    tmp_path: Path,
) -> None:
    request, _ = seeded_home(tmp_path, agents=1, routes=0)
    base = _managed_state(request, tmp_path)
    registry = fixture_registry(request.home)
    config = read_config(request.config, home=request.home)
    assert config == base
    bootstrap = request.config.read_bytes()
    state = prepare_managed_birth(config, registry=registry, meiva_home=request.home)
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        provisioned.aliases,
        lambda: datetime(2026, 12, 17, tzinfo=UTC),
        lambda: _CHILD,
        register,
        asyncio.Event(),
    )
    parent = config.agents[0].agent
    alias = await birth.create_child(
        parent, SpawnAgent(model="child-model", label="child"), nullcontext
    )
    (child,) = registered
    assert request.config.read_bytes() == bootstrap
    assert not (request.home / "state" / "births").exists()
    assert registry.managed_children() == (child,)
    facts = child.managed_birth
    assert facts is not None and facts.alias == alias

    child.workspace.rmdir()
    resumed = prepare_managed_birth(config, registry=registry, meiva_home=request.home)
    assert resumed is not None
    resumed_agents = provision(
        writes,
        resumed.config,
        home=request.home,
        user_home=request.home,
    ).local_agents
    assert resumed_agents == {parent}
    assert registry.managed_children() == (child,)


async def test_managed_birth_commits_registry_and_number_together(
    tmp_path: Path,
) -> None:
    request, _ = seeded_home(tmp_path, agents=1, routes=0)
    base = _managed_state(request, tmp_path)
    registry = fixture_registry(request.home)
    config = read_config(request.config, home=request.home)
    assert config == base
    state = prepare_managed_birth(config, registry=registry, meiva_home=request.home)
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        provisioned.aliases,
        lambda: datetime(2026, 12, 17, tzinfo=UTC),
        lambda: _CHILD,
        register,
        asyncio.Event(),
    )
    blocker = route_row(RouteConfig(agent=_CHILD, host_node="air"))
    with registry.write() as conn:
        _ = upsert_rows(conn, (blocker,), recorded_at=registry.recorded_at())
    parent = config.agents[0].agent
    with pytest.raises(RegistryConflictError, match="registered as a remote route"):
        _ = await birth.create_child(
            parent, SpawnAgent(model="child-model", label="child"), nullcontext
        )
    assert not (tmp_path / "child-workspaces" / str(_CHILD)).exists()
    assert not registered
    with HOST_DB.read(registry.database, timeout_s=2) as conn:
        assert conn.execute(
            "SELECT kind FROM host_agent_registry WHERE agent_uuid = ?", (str(_CHILD),)
        ).fetchone() == ("route",)
        assert conn.execute("SELECT COUNT(*) FROM host_agent_numbers").fetchone() == (0,)
        assert conn.execute(
            "SELECT next_ordinal FROM host_agent_number_head WHERE singleton = 1"
        ).fetchone() == (0,)
    with registry.write() as conn:
        _ = conn.execute("DELETE FROM host_agent_registry WHERE agent_uuid = ?", (str(_CHILD),))

    alias = await birth.create_child(
        parent, SpawnAgent(model="child-model", label="child"), nullcontext
    )
    assert alias == 101
    (child,) = registered
    assert child.agent == _CHILD
    assert child.managed_birth is not None and child.managed_birth.alias == alias
    with HOST_DB.read(registry.database, timeout_s=2) as conn:
        assert conn.execute("SELECT agent, alias FROM host_agent_numbers").fetchone() == (
            str(_CHILD),
            alias,
        )
        assert conn.execute(
            "SELECT next_ordinal FROM host_agent_number_head WHERE singleton = 1"
        ).fetchone() == (1,)


def test_host_registry_update_model_persists_columns_and_entry_json(tmp_path: Path) -> None:
    agent = _CHILD
    entry = AgentConfig(
        agent=agent,
        host_node="mini",
        workspace=tmp_path / "ws",
        activate=True,
        harness=Harness.ANTIGRAVITY,
        model=None,
        reasoning_effort=None,
    )
    registry = HostRegistry(tmp_path, darwin=False, now=lambda: datetime(2026, 12, 21, tzinfo=UTC))
    registry.seed(source_sha256="seed", agents=(entry,))

    assert registry.update_model(agent, model="gemini-4-neon", reasoning_effort="high") == (
        True,
        "gemini-4-neon",
        "high",
    )
    assert registry.update_model(agent, model="gemini-4-neon", reasoning_effort="high") == (
        False,
        "gemini-4-neon",
        "high",
    )
    row_adapter = TypeAdapter(tuple[str | None, str | None, str])
    with HOST_DB.read(registry.database, timeout_s=2) as conn:
        raw_row: object = conn.execute(
            "SELECT model, reasoning_effort, entry_json FROM host_agent_registry WHERE agent_uuid = ?",
            (str(agent),),
        ).fetchone()
    model, effort, entry_json = row_adapter.validate_python(raw_row, strict=True)
    assert (model, effort) == ("gemini-4-neon", "high")
    reloaded = AgentConfig.model_validate_json(entry_json)
    assert (reloaded.model, reloaded.reasoning_effort) == ("gemini-4-neon", "high")

    assert registry.update_model(agent, model="gemini-pro-orchestrator", reasoning_effort=None) == (
        True,
        "gemini-pro-orchestrator",
        None,
    )
    with HOST_DB.read(registry.database, timeout_s=2) as conn:
        raw_row = conn.execute(
            "SELECT model, reasoning_effort, entry_json FROM host_agent_registry WHERE agent_uuid = ?",
            (str(agent),),
        ).fetchone()
    model, effort, entry_json = row_adapter.validate_python(raw_row, strict=True)
    assert (model, effort) == ("gemini-pro-orchestrator", None)
    reloaded = AgentConfig.model_validate_json(entry_json)
    assert (reloaded.model, reloaded.reasoning_effort) == ("gemini-pro-orchestrator", None)
