import json
import os
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.legacy_aliases import legacy_alias_payload
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    MembershipDocument,
    NodeKey,
    PeerContractError,
    body_digest,
    canonical_json,
)
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    import_host_schedule,
    install_host_schedule_schema,
)
from base.daemon.schedules.host_read import ScheduleReadSeed, seed_host_schedule_reads
from base.daemon.schedules.sqlite_store import MachineScheduleScope
from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NodeConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import provision

_DUE = datetime(2020, 1, 1, tzinfo=UTC)
_TOKEN = "fixture-only-local-token-aaaaaaaaaaaaaaaa"  # noqa: S105
_CALLER = 51
_REMOTE = 111


def _signed(record: MembershipDocument | PlacementLink) -> dict[str, str]:
    return {"payload": record.signing_bytes().decode(), "signature": record.signature.hex()}


def _seed_machine(
    home: Path, node: str, *, paused: bool, caller_script: str
) -> HostScheduleDefinition:
    definition = HostScheduleDefinition(
        schedule_id=_REMOTE if paused else _CALLER,
        trigger_kind="at",
        script="raise AssertionError('Paused remote schedule executed')"
        if paused
        else caller_script,
        timeout_seconds=70,
        next_launch_at=_DUE,
        enabled=True,
        run_at=_DUE,
        cron_expr=None,
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
    )
    state = home / "state"
    state.mkdir()
    with write_transaction(state / "node.db", darwin=False, timeout_s=3) as conn:
        MachineScheduleScope(CLUSTER, node, paused).bind(conn)
        install_host_schedule_schema(conn)
        import_host_schedule(conn, definition)
        seed_host_schedule_reads(
            conn,
            machine=node,
            host_agent_id=None,
            generation=0,
            rows=(
                ScheduleReadSeed(
                    id=definition.schedule_id,
                    name=f"fixture-{node}",
                    description="Remote schedule fixture" if paused else None,
                    enabled=True,
                    status="scheduled",
                    last_error=None,
                    created_at=_DUE,
                    updated_at=_DUE,
                    created_by_agent_id=None,
                    next_launch_at=_DUE,
                ),
            ),
        )
    return definition


def _install_agent(
    home: Path,
    node: str,
    agent: UUID,
    alias: int,
    link: PlacementLink,
    membership: MembershipDocument,
) -> dict[str, object]:
    directory = home / "state" / "agents" / str(agent)
    directory.mkdir(parents=True)
    with write_transaction(directory / "agent.db", darwin=False, timeout_s=3) as conn:
        authority = AgentAuthorityStore(CLUSTER, agent, node)
        authority.create_schema(conn)
        authority.observe(conn, trust=verify_document(membership), chain=(link,))
        seed_host_schedule_reads(conn, machine=node, host_agent_id=alias, generation=0, rows=())
        if node == "air":
            return _install_archived_directory(conn, directory, alias, link)
    return {
        "directory_facts": {
            "label": "Local fixture",
            "spawner": "fixture",
            "display_to_user": True,
            "last_active_at": _DUE.isoformat(),
        }
    }


def _install_archived_directory(
    conn: Connection,
    directory: Path,
    alias: int,
    link: PlacementLink,
) -> dict[str, object]:
    scope = "b" * 64
    _ = conn.execute("CREATE TABLE legacy_offline_scope(scope TEXT PRIMARY KEY) STRICT")
    _ = conn.execute("INSERT INTO legacy_offline_scope VALUES (?)", (scope,))
    _ = conn.execute("""
        CREATE TABLE legacy_offline_facts (
            source_table TEXT, source_key TEXT, source_sha256 TEXT, source_json TEXT
        ) STRICT
        """)
    sources: dict[str, object] = {
        "agents": {"id": alias, "label": "Remote fixture"},
        "agents_meta": {
            "id": alias,
            "display_to_user": False,
            "machine": "retired-fixture",
            "spawner": "fixture",
            "last_active_at": None,
            "spawned_at": _DUE.isoformat(),
        },
    }
    hashes: dict[str, object] = {}
    for table, fields in sources.items():
        value = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        digest = body_digest(b'{"table":"' + table.encode() + b'","row":' + value.encode() + b"}")
        hashes[table] = digest
        _ = conn.execute(
            "INSERT INTO legacy_offline_facts VALUES (?, ?, ?, ?)",
            (table, json.dumps([alias]), digest, value),
        )
    receipt = canonical_json(
        {
            "version": 1,
            "alias": alias,
            "agent_uuid": str(link.agent),
            "owner": link.host_node,
            "read_only_archive": True,
            "status": "inactive_blocked",
            "scope_sha256": scope,
            "origin_sha256": body_digest(link.signing_bytes() + link.signature),
            "blockers": ["blocked:missing_original_workspace_inventory"],
            "inbox_count": 0,
        }
    )
    path = directory / "migration-receipt.json"
    _ = path.write_bytes(receipt)
    path.chmod(0o600)
    return {
        "directory_only": True,
        "directory_source_sha256": body_digest(canonical_json(hashes)),
        "migration_receipt_sha256": body_digest(receipt),
        "harness": "meiva",
    }


def _configure(
    parent: Path,
    node: str,
    ports: dict[str, tuple[int, int]],
    *,
    caller_script: str = "pass",
) -> tuple[Path, Path]:
    home = parent / node
    home.mkdir()
    work = parent / f"{node}-workspace"
    work.mkdir()
    for file, secret in (
        ("node-token", _TOKEN),
        ("node-key", KEYS[node].private_bytes_raw().hex()),
        ("cluster-token", "cluster-token-0123456789abcdef"),
    ):
        path = home / file
        _ = path.write_text(secret)
        path.chmod(0o600)
    paused = node == "air"
    agent, other = (OTHER_AGENT, AGENT) if paused else (AGENT, OTHER_AGENT)
    peer = "mini" if paused else "air"
    own = signed_link(
        index=0, host=node, kind=LinkKind.ORIGIN, previous=None, signer="operator", agent=agent
    )
    remote = signed_link(
        index=0, host=peer, kind=LinkKind.ORIGIN, previous=None, signer="operator", agent=other
    )
    membership = signed_membership(
        nodes=tuple(NodeKey(key, public_key(KEYS[key])) for key in sorted(ports))
    )
    cut = "a" * 64
    aliases = legacy_alias_payload(CLUSTER, cut, [(42, AGENT), (43, OTHER_AGENT)])
    definition = _seed_machine(home, node, paused=paused, caller_script=caller_script)
    directory = _install_agent(home, node, agent, 43 if paused else 42, own, membership)
    profile: dict[str, object] = {
        "node": node,
        "cluster": CLUSTER,
        "operator_key": public_key(KEYS["operator"]).hex(),
        "genesis_digest": verify_document(membership).revision.digest,
        "membership": [_signed(membership)],
        "local_token_file": str(home / "node-token"),
        "port": ports[node][0],
        "poll_s": 0.05,
        "peer": {
            "port": ports[node][1],
            "node_key_file": str(home / "node-key"),
            "cluster_token_file": str(home / "cluster-token"),
            "endpoints": {peer: f"http://127.0.0.1:{ports[peer][1]}"},
        },
        "cluster_read": {
            "expected_nodes": sorted(ports),
            "machine_paused": paused,
            "machine_readers": {} if paused else {str(_CALLER): ["agents", "schedules"]},
        },
        "legacy_aliases": {
            "source_sha256": cut,
            "document": {
                "payload": aliases.decode(),
                "signature": KEYS["operator"].sign(aliases).hex(),
            },
        },
        "agents": [
            {
                "agent": str(agent),
                "placement": [_signed(own)],
                "activate": False,
                "workspace": str(work),
                **directory,
            }
        ],
        "routes": [{"agent": str(other), "placement": [_signed(remote)]}],
    }
    return home, _write_profile(home, work, profile, definition, paused=paused)


def _write_profile(
    home: Path,
    work: Path,
    profile: dict[str, object],
    definition: HostScheduleDefinition,
    *,
    paused: bool,
) -> Path:
    if not paused:
        profile["machine_schedules"] = {
            "workspace": str(work),
            "node_key_file": str(home / "node-key"),
            "script_digests": {str(definition.schedule_id): definition.script_digest},
        }
    config = home / "node.json"
    _ = config.write_text(json.dumps(profile))
    return config


def test_directory_only_profile_stays_outside_execution_and_history(tmp_path: Path) -> None:
    ports = {"mini": (3001, 3002), "air": (3003, 3004)}
    _, file = _configure(tmp_path.resolve(), "air", ports)
    profile = NodeConfig.model_validate_json(file.read_bytes())
    agent = profile.agents[0]
    assert agent.directory_only and not agent.activate and profile.history_receipts() == {}
    for forbidden in (
        {"activate": True},
        {"enable_schedules": True},
        {"migration_references_sha256": "1" * 64},
    ):
        with pytest.raises(ValidationError, match="directory-only Agents cannot"):
            _ = AgentConfig.model_validate_json(
                json.dumps({**agent.model_dump(mode="json"), **forbidden})
            )


class _NoWake:
    def wake(self, agent: UUID) -> None:
        raise AssertionError(f"Directory-only Agent was woken: {agent}")


def _staged_authority(home: Path, config: NodeConfig) -> HostLocalWrites:
    membership = MembershipLog(
        config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest
    )
    node = HostLocalNode(
        home / "state" / "agents",
        home / "state" / "node.db",
        membership,
        config.node,
        False,
        3,
        Lock(),
    )
    return HostLocalWrites(node, lambda _origin, _agent: False, _NoWake())


@pytest.mark.parametrize("damage", ("missing_scope", "pending_work", "active", None))
def test_directory_only_authority_requires_complete_inactive_cut(
    tmp_path: Path, damage: str | None
) -> None:
    home, file = _configure(tmp_path.resolve(), "air", {"mini": (3001, 3002), "air": (3003, 3004)})
    config = NodeConfig.model_validate_json(file.read_bytes())
    writes = _staged_authority(home, config)
    agent = config.agents[0]
    database = writes.node.agent_state_dir / str(agent.agent) / "agent.db"
    placement = AgentAuthorityStore(config.cluster, agent.agent, config.node)
    if damage is not None:
        _damage_directory_fixture(database, agent, placement, damage)
        with pytest.raises((PeerContractError, ValueError)):
            _ = provision(writes, config, home=home, euid=os.geteuid(), user_home=home)
        with read_transaction(database, timeout_s=3) as conn:
            assert placement.read(conn).status is not AuthorityStatus.DIRECTORY_ONLY
        return
    for _ in range(2):
        assert not provision(
            writes, config, home=home, euid=os.geteuid(), user_home=home
        ).local_agents
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        assert placement.read(conn).status is AuthorityStatus.DIRECTORY_ONLY
        trust = verify_document(
            signed_membership(
                nodes=tuple(NodeKey(key, public_key(KEYS[key])) for key in ("air", "mini"))
            )
        )
        with pytest.raises(
            PeerContractError, match="directory-only Agent authority cannot activate"
        ):
            placement.activate(conn, trust=trust, chain=agent.chain())


def _damage_directory_fixture(
    database: Path, agent: AgentConfig, authority: AgentAuthorityStore, damage: str
) -> None:
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        if damage == "missing_scope":
            _ = conn.execute("DELETE FROM legacy_offline_scope")
        elif damage == "pending_work":
            _ = conn.execute("CREATE TABLE host_inbox(id INTEGER)")
            _ = conn.execute("INSERT INTO host_inbox VALUES (1)")
        elif damage == "active":
            trust = verify_document(
                signed_membership(
                    nodes=tuple(NodeKey(key, public_key(KEYS[key])) for key in ("air", "mini"))
                )
            )
            authority.activate(conn, trust=trust, chain=agent.chain())
