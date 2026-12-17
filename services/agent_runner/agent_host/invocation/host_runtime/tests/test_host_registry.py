import asyncio
import json
import os
import shutil
import stat
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.agents.incarnation.host_sdk import SpawnAgent
from base.cluster.authority.peer_contract.legacy_aliases import verify_legacy_aliases
from base.cluster.authority.peer_contract.tests.signing import (
    KEYS,
    cluster_trust,
    signed_membership,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, AgentNumbering, body_digest
from base.db.sqlite.write import write_transaction
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    configure_birth,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
    read_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import provision
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_json_ops import (
    export_legacy_registry,
    shrink_host_json,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.registry_import import (
    import_legacy_registry,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import (
    RegistryConflictError,
)
from services.agent_runner.host_deploy import (
    AgentRegistryMissingError,
    read_active_agent_ids,
)

from .birth_fixture import birth_writer, fixture_registry
from .registry_fixture import legacy_home

_OBJECT = TypeAdapter(dict[str, object])
_CHILD = UUID("0190a000-0000-7000-8000-000000000007")
_OFFLINE = UUID("0190a000-0000-7000-8000-000000000008")


def _aliases(config: NodeConfig) -> dict[int, UUID]:
    document = config.legacy_aliases
    assert document is not None
    payload, signature = document.document.evidence()
    verified = verify_legacy_aliases(
        cluster_trust(), payload, signature, expected_cut=document.source_sha256
    )
    return dict(verified.by_alias)


def test_import_reproduces_the_legacy_roster_and_is_idempotent(tmp_path: Path) -> None:
    request, legacy = legacy_home(tmp_path, agents=20, routes=30)
    raw = request.config.read_bytes()
    registry = fixture_registry(request.home)

    first = import_legacy_registry(registry, request.config)
    assert (first.imported, first.configured, first.routes, first.written) == (True, 21, 30, 51)
    assert read_config(request.config, home=request.home) == legacy
    again = import_legacy_registry(registry, request.config)
    assert not again.imported
    assert again.source_sha256 == first.source_sha256
    assert request.config.read_bytes() == raw


def test_import_merges_a_changed_legacy_file_and_rejects_a_kind_change(tmp_path: Path) -> None:
    request, legacy = legacy_home(tmp_path, agents=3, routes=2)
    registry = fixture_registry(request.home)
    _ = import_legacy_registry(registry, request.config)
    renamed = legacy.agents[1].model_copy(update={"model": "claude-renamed"})
    edited = legacy.model_copy(update={"agents": [legacy.agents[0], renamed, *legacy.agents[2:]]})
    _ = request.config.write_text(edited.model_dump_json(exclude_unset=True))
    merged = import_legacy_registry(registry, request.config)
    assert (merged.imported, merged.written) == (True, 1)
    assert read_config(request.config, home=request.home).agents[1].model == "claude-renamed"

    route = legacy.routes[0]
    moved = legacy.agents[1].model_copy(update={"agent": route.agent, "placement": route.placement})
    clash = edited.model_copy(
        update={"agents": [*edited.agents, moved], "routes": legacy.routes[1:]}
    )
    _ = request.config.write_text(clash.model_dump_json(exclude_unset=True))
    with pytest.raises(RegistryConflictError, match="already registered as route"):
        _ = import_legacy_registry(registry, request.config)
    assert read_config(request.config, home=request.home) == edited


def test_shrink_of_a_thousand_agent_home_keeps_roster_and_aliases(tmp_path: Path) -> None:
    request, legacy = legacy_home(tmp_path, agents=1000, routes=2000)
    original = request.config.read_bytes()
    assert len(original) > 1_000_000
    registry = fixture_registry(request.home)

    shrunk = shrink_host_json(registry, request.config)
    assert shrunk.bytes_before == len(original)
    assert shrunk.bytes_after == len(request.config.read_bytes()) < 2048
    assert (
        not {"agents", "routes", "membership", "legacy_aliases"}
        & _OBJECT.validate_json(request.config.read_bytes()).keys()
    )
    migrated = read_config(request.config, home=request.home)
    assert migrated == legacy
    assert _aliases(migrated) == _aliases(legacy)
    assert shrunk.backup_dir is not None
    backup = Path(shrunk.backup_dir) / request.config.name
    assert backup.read_bytes() == original
    assert NodeConfig.model_validate_json(backup.read_bytes()) == legacy
    assert shrink_host_json(registry, request.config).backup_dir is None

    _ = shutil.copy2(backup, request.config)
    assert read_config(request.config, home=request.home) == legacy


def test_offline_birth_writes_only_host_db(tmp_path: Path) -> None:
    request, legacy = legacy_home(tmp_path, agents=2, routes=1)
    registry = fixture_registry(request.home)
    _ = shrink_host_json(registry, request.config)
    bootstrap = request.config.read_bytes()
    receipt = configure_birth(
        replace(request, operation_key=request.operation_key),
        allocate_agent=lambda: _OFFLINE,
        registry=registry,
    )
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
    request, legacy = legacy_home(tmp_path, agents=4, routes=2, active=2)
    expected = tuple(
        str(entry.agent) for entry in legacy.agents if entry.activate and not entry.directory_only
    )
    assert len(expected) == 3
    assert read_active_agent_ids(request.home, request.config) == expected
    registry = fixture_registry(request.home)
    _ = shrink_host_json(registry, request.config)
    assert read_active_agent_ids(request.home, request.config) == expected
    _ = configure_birth(request, allocate_agent=lambda: _OFFLINE, registry=registry)
    assert read_active_agent_ids(request.home, request.config) == (*expected, str(_OFFLINE))

    (request.home / "state" / "host.db").unlink()
    with pytest.raises(AgentRegistryMissingError, match="host registry import"):
        _ = read_active_agent_ids(request.home, request.config)


def _managed_state(request: BirthRequest, tmp_path: Path) -> NodeConfig:
    unsigned = replace(
        signed_membership(), agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),))
    )
    membership = unsigned.signing_bytes()
    workspace = tmp_path / "child-workspaces"
    workspace.mkdir(mode=0o700)
    executable = Path("/usr/bin/false").resolve()
    config = read_config(request.config, home=request.home).model_copy(
        update={
            "genesis_digest": body_digest(membership),
            "membership": [
                SignedDocument(
                    payload=membership.decode(), signature=KEYS[OPERATOR].sign(membership).hex()
                )
            ],
            "legacy_aliases": None,
            "claude": executable,
            "workspace_root": workspace,
            "node_key_file": request.key_file,
            "enable_sdk": True,
        }
    )
    _ = request.config.write_text(config.model_dump_json(exclude_unset=True))
    return config


async def test_managed_birth_writes_only_host_db_and_export_restores_legacy_files(
    tmp_path: Path,
) -> None:
    request, _ = legacy_home(tmp_path, agents=1, routes=0)
    base = _managed_state(request, tmp_path)
    registry = fixture_registry(request.home)
    _ = shrink_host_json(registry, request.config)
    config = read_config(request.config, home=request.home)
    assert config == base
    bootstrap = request.config.read_bytes()
    state = prepare_managed_birth(
        config, registry=registry, uid=os.geteuid(), user_home=request.home
    )
    assert state is not None
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        registered.append(entry)

    birth = ManagedBirthService(
        state,
        writes,
        provisioned.trust,
        provisioned.aliases,
        lambda: datetime(2026, 12, 17, tzinfo=UTC),
        lambda: _CHILD,
        register,
        asyncio.Event(),
    )
    parent = config.agents[0].agent
    alias = await birth.create_child(parent, SpawnAgent(model="child-model"), nullcontext)
    (child,) = registered
    assert request.config.read_bytes() == bootstrap
    births = request.home / "state" / "births"
    managed_file = request.home / "state" / "managed-chat-births.json"
    assert not births.exists() and not managed_file.exists()
    assert registry.managed_children() == (child,)

    _ = export_legacy_registry(registry, request.config)
    assert NodeConfig.model_validate_json(request.config.read_bytes()) == config
    legacy_children = NodeConfig.model_validate_json(managed_file.read_bytes()).agents
    assert legacy_children[-1] == child
    facts = child.managed_birth
    assert facts is not None and facts.alias == alias
    journal = births / f"{facts.receipt}.json"
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600

    with write_transaction(registry.database, darwin=False, timeout_s=2) as conn:
        _ = conn.execute("DELETE FROM host_agent_registry WHERE kind = 'managed'")
        _ = conn.execute("DELETE FROM host_birth_reservations")
        _ = conn.execute("DELETE FROM host_registry_documents WHERE name = 'registry_import'")
    reimported = import_legacy_registry(registry, request.config)
    assert (reimported.managed, reimported.reservations) == (1, 1)
    reloaded = prepare_managed_birth(
        read_config(request.config, home=request.home),
        registry=registry,
        uid=os.geteuid(),
        user_home=request.home,
    )
    assert reloaded is not None
    assert reloaded.config.agents[-1] == child


def test_bootstrap_without_an_imported_registry_fails_fast(tmp_path: Path) -> None:
    request, _ = legacy_home(tmp_path, agents=1, routes=0)
    document = _OBJECT.validate_json(request.config.read_bytes())
    for field in ("agents", "routes", "membership", "legacy_aliases"):
        del document[field]
    _ = request.config.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="no Agent registry"):
        _ = read_config(request.config, home=request.home)
    with pytest.raises(ValueError, match="no Agent registry"):
        _ = import_legacy_registry(fixture_registry(request.home), request.config)
