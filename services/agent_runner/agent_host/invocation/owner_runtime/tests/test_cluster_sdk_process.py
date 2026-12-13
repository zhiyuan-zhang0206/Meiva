import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError, ReadAgentDirectory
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
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    import_owner_schedule,
    install_owner_schedule_schema,
)
from base.daemon.schedules.owner_read import ScheduleReadSeed, seed_owner_schedule_reads
from base.daemon.schedules.sqlite_store import MachineScheduleScope
from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import provision

_DUE = datetime(2020, 1, 1, tzinfo=UTC)
_TOKEN = "fixture-only-local-token-aaaaaaaaaaaaaaaa"  # noqa: S105
_CALLER = 51
_REMOTE = 111
_SDK_SCRIPT = """
import os
import time
from pathlib import Path

assert 'MEIVA_DB_URL' not in os.environ
assert 'MEIVA_REDIS_URL' not in os.environ
assert 'MEIVA_CLUSTER_SECRET' not in os.environ
import meiva
from base.agents.incarnation.owner_sdk import OwnerSDKError

roster = meiva.agents.list_agents(limit=1)
assert [row.agent_id for row in roster.agents] == [43] and roster.next_cursor == 43
second = meiva.agents.list_agents(before_id=roster.next_cursor, limit=1)
assert [row.agent_id for row in second.agents] == [42] and second.next_cursor is None
hidden = meiva.agents.list_agents(display_to_user=False, query='#43')
assert [row.agent_id for row in hidden.agents] == [43]
assert hidden.agents[0].machine == 'retired-fixture' and hidden.agents[0].label == 'Remote fixture'
assert hidden.agents[0].status == 'idling'
all_schedules = meiva.schedules.list()
assert [row.id for row in all_schedules] == [111, 51]
assert all_schedules[1].status == 'running'
remote = meiva.schedules.get(111)
assert remote.enabled and remote.machine == 'air' and remote.status == 'scheduled'
assert remote.description == 'Remote schedule fixture' and remote.script is None
try:
    meiva.schedules.get(999)
except OwnerSDKError as exc:
    assert 'schedule_not_found' in str(exc)
else:
    raise AssertionError('Unknown schedule was returned')
Path('complete-coverage').touch()
deadline = time.monotonic() + 35
while not Path('peer-stopped').exists():
    assert time.monotonic() < deadline
    time.sleep(0.05)
for query in (meiva.agents.list_agents, meiva.schedules.list):
    try:
        query()
    except OwnerSDKError as exc:
        assert 'cluster_unavailable' in str(exc)
    else:
        raise AssertionError('Incomplete cluster unexpectedly returned data')
Path('unavailable-confirmed').touch()
"""
_STALE_SCRIPT = """
from pathlib import Path
import meiva
from base.agents.incarnation.owner_sdk import OwnerSDKError

try:
    meiva.agents.list_agents()
except OwnerSDKError as exc:
    assert 'cluster_unavailable' in str(exc)
else:
    raise AssertionError('An old owner generation entered the cluster directory')
Path('stale-refused').touch()
"""


def _signed(record: MembershipDocument | PlacementLink) -> dict[str, str]:
    return {"payload": record.signing_bytes().decode(), "signature": record.signature.hex()}


def _seed_machine(
    home: Path, node: str, *, paused: bool, caller_script: str
) -> OwnerScheduleDefinition:
    definition = OwnerScheduleDefinition(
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
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, definition)
        seed_owner_schedule_reads(
            conn,
            machine=node,
            owner_agent_id=None,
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
        seed_owner_schedule_reads(conn, machine=node, owner_agent_id=alias, generation=0, rows=())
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
            "owner": link.owner_node,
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
    caller_script: str = _SDK_SCRIPT,
) -> tuple[Path, Path]:
    home = parent / node
    home.mkdir()
    work = parent / f"{node}-workspace"
    work.mkdir()
    for file, secret in (
        ("node-token", _TOKEN),
        ("node-key", KEYS[node].private_bytes_raw().hex()),
    ):
        path = home / file
        _ = path.write_text(secret)
        path.chmod(0o600)
    paused = node == "air"
    agent, other = (OTHER_AGENT, AGENT) if paused else (AGENT, OTHER_AGENT)
    peer = "mini" if paused else "air"
    own = signed_link(
        index=0, owner=node, kind=LinkKind.ORIGIN, previous=None, signer="operator", agent=agent
    )
    remote = signed_link(
        index=0, owner=peer, kind=LinkKind.ORIGIN, previous=None, signer="operator", agent=other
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
    definition: OwnerScheduleDefinition,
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


def _hold_newer_remote_placement(config: Path) -> None:
    document = NodeConfig.model_validate_json(config.read_bytes())
    route = document.routes[0]
    origin = route.chain()[0]
    moved = signed_link(
        index=1,
        owner="mini",
        kind=LinkKind.HANDOFF,
        previous=origin,
        signer="air",
        agent=route.agent,
    )
    returned = signed_link(
        index=2,
        owner="air",
        kind=LinkKind.HANDOFF,
        previous=moved,
        signer="mini",
        agent=route.agent,
    )
    route.placement.extend(SignedDocument(**_signed(link)) for link in (moved, returned))
    _ = config.write_text(document.model_dump_json())


@asynccontextmanager
async def _owner(
    home: Path, config: Path, peer_port: int
) -> AsyncGenerator[asyncio.subprocess.Process]:
    with (home / "owner.log").open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "services.agent_runner.agent_host.invocation.owner_runtime",
            "--home",
            str(home),
            "--config",
            str(config),
            env={
                "HOME": str(home),
                "MEIVA_HOME": str(home),
                "MEIVA_CONFIG_FETCH": "skip",
                "PATH": os.defpath,
            },
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            async with httpx.AsyncClient(timeout=0.5, trust_env=False) as client:
                for _ in range(200):
                    assert process.returncode is None
                    try:
                        response = await client.get(f"http://127.0.0.1:{peer_port}/healthz")
                    except httpx.RequestError:
                        await asyncio.sleep(0.05)
                        continue
                    assert response.status_code == 200
                    break
                else:
                    pytest.fail("peer listener is unavailable")
            yield process
        except BaseException as exc:
            exc.add_note((home / "owner.log").read_text(errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                _ = await asyncio.wait_for(process.wait(), 10)


async def _await_marker(work: Path, marker: str) -> None:
    for _ in range(480):
        if (work / marker).is_file():
            return
        await asyncio.sleep(0.05)
    pytest.fail(f"schedule child did not write {marker}")


@pytest.mark.parametrize("retained_enrollment", [False, True])
async def test_schedule_sdk_uses_complete_signed_cluster_or_refuses(
    unused_tcp_port_factory: Callable[[], int],
    retained_enrollment: bool,
) -> None:
    with TemporaryDirectory(prefix="mh-csdk.", dir="/tmp") as directory:
        root = Path(directory).resolve()
        ports = {
            node: (unused_tcp_port_factory(), unused_tcp_port_factory()) for node in ("mini", "air")
        }
        one, one_config = _configure(root, "mini", ports)
        two, two_config = _configure(root, "air", ports)
        if retained_enrollment:
            custody = root / "air-enrollment"
            custody.mkdir(mode=0o700)
            key = custody / "node-key.hex"
            _ = (two / "node-key").rename(key)
            profile = NodeConfig.model_validate_json(two_config.read_bytes())
            assert profile.peer is not None
            profile.peer.node_key_home = custody
            profile.peer.node_key_file = key
            _ = two_config.write_text(profile.model_dump_json())
        work = root / "mini-workspace" / str(_CALLER)
        async with (
            _owner(two, two_config, ports["air"][1]) as remote,
            _owner(one, one_config, ports["mini"][1]),
        ):
            await _await_marker(work, "complete-coverage")
            unauthorized = OwnerSDKClient(one / "run" / "owner-sdk.sock")
            with pytest.raises(OwnerSDKError, match="unauthorized"):
                _ = await asyncio.to_thread(unauthorized.read_agents, ReadAgentDirectory())
            remote.terminate()
            _ = await asyncio.wait_for(remote.wait(), 10)
            (work / "peer-stopped").touch()
            await _await_marker(work, "unavailable-confirmed")


async def test_schedule_sdk_refuses_an_older_signed_owner_generation(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    with TemporaryDirectory(prefix="mh-csdk.", dir="/tmp") as directory:
        root = Path(directory).resolve()
        ports = {
            node: (unused_tcp_port_factory(), unused_tcp_port_factory()) for node in ("mini", "air")
        }
        one, one_config = _configure(root, "mini", ports, caller_script=_STALE_SCRIPT)
        two, two_config = _configure(root, "air", ports)
        _hold_newer_remote_placement(one_config)
        async with (
            _owner(two, two_config, ports["air"][1]),
            _owner(one, one_config, ports["mini"][1]),
        ):
            await _await_marker(root / "mini-workspace" / str(_CALLER), "stale-refused")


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


def _staged_authority(home: Path, config: NodeConfig) -> OwnerLocalWrites:
    membership = MembershipLog(
        config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest
    )
    node = OwnerLocalNode(
        home / "state" / "agents",
        home / "state" / "node.db",
        membership,
        config.node,
        False,
        3,
        Lock(),
    )
    return OwnerLocalWrites(node, lambda _origin, _agent: False, _NoWake())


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
            _ = provision(writes, config, home=home, euid=os.geteuid())
        with read_transaction(database, timeout_s=3) as conn:
            assert placement.read(conn).status is not AuthorityStatus.DIRECTORY_ONLY
        return
    for _ in range(2):
        assert not provision(writes, config, home=home, euid=os.geteuid()).local_agents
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
            _ = conn.execute("CREATE TABLE owner_inbox(id INTEGER)")
            _ = conn.execute("INSERT INTO owner_inbox VALUES (1)")
        elif damage == "active":
            trust = verify_document(
                signed_membership(
                    nodes=tuple(NodeKey(key, public_key(KEYS[key])) for key in ("air", "mini"))
                )
            )
            authority.activate(conn, trust=trust, chain=agent.chain())
