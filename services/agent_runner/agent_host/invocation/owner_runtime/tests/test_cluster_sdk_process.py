import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx
import pytest

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError, ReadAgentDirectory
from base.cluster.authority.peer_contract.legacy_aliases import legacy_alias_payload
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
from base.cluster.authority.peer_contract.trust import MembershipDocument, NodeKey
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    import_owner_schedule,
    install_owner_schedule_schema,
)
from base.daemon.schedules.owner_read import ScheduleReadSeed, seed_owner_schedule_reads
from base.daemon.schedules.sqlite_store import MachineScheduleScope
from base.db.sqlite.write import write_transaction
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    NodeConfig,
    SignedDocument,
)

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
assert hidden.agents[0].machine == 'air' and hidden.agents[0].label == 'Remote fixture'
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
) -> None:
    directory = home / "state" / "agents" / str(agent)
    directory.mkdir(parents=True)
    with write_transaction(directory / "agent.db", darwin=False, timeout_s=3) as conn:
        authority = AgentAuthorityStore(CLUSTER, agent, node)
        authority.create_schema(conn)
        authority.observe(conn, trust=verify_document(membership), chain=(link,))
        seed_owner_schedule_reads(conn, machine=node, owner_agent_id=alias, generation=0, rows=())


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
    _install_agent(home, node, agent, 43 if paused else 42, own, membership)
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
                "directory_facts": {
                    "label": "Remote fixture" if paused else "Local fixture",
                    "spawner": "fixture",
                    "display_to_user": not paused,
                    "last_active_at": _DUE.isoformat(),
                },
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


async def test_schedule_sdk_uses_complete_signed_cluster_or_refuses(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    with TemporaryDirectory(prefix="mh-csdk.", dir="/tmp") as directory:
        root = Path(directory).resolve()
        ports = {
            node: (unused_tcp_port_factory(), unused_tcp_port_factory()) for node in ("mini", "air")
        }
        one, one_config = _configure(root, "mini", ports)
        two, two_config = _configure(root, "air", ports)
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
