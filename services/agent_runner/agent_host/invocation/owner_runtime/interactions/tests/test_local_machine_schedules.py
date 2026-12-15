from __future__ import annotations

import asyncio
import hashlib
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import body_digest
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    ScheduleWake,
    import_owner_schedule,
    install_owner_schedule_schema,
)
from base.daemon.schedules.owner_read import ScheduleReadSeed, seed_owner_schedule_reads
from base.db.sqlite.write import write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.owner_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
)
from services.agent_runner.external_mcp import EventHub

_AGENT_ALIAS = 405
_SLOT = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _make_bridge(root: Path, *, now: datetime = _SLOT) -> HostExternalMcpBridge:
    agents_dir = root / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis_doc = signed_membership()
    genesis = body_digest(genesis_doc.signing_bytes())
    writes = OwnerLocalWrites(
        OwnerLocalNode(
            agents_dir,
            root / "node.db",
            MembershipLog(CLUSTER, public_key(KEYS["operator"]), genesis),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda _p, _a: True,
        _NoWake(),
    )
    writes.append_membership(genesis_doc)
    writes.activate(AGENT, (signed_origin("mini"),))

    async def no_turn(_turn: OwnerTurnInput) -> OwnerTurnResult:
        raise AssertionError("not expected")

    uuids = iter(UUID(f"0190a000-0000-7000-8000-{i:012d}") for i in range(100, 120))
    return HostExternalMcpBridge(
        host_db_path=ensure_host_db(root / "state"),
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: next(uuids),
        hub=EventHub(clock=lambda: now),
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        aliases=LegacyAgentAliases(
            by_agent={AGENT: _AGENT_ALIAS},
            by_alias={_AGENT_ALIAS: AGENT},
            digest=hashlib.sha256(b"mini").hexdigest(),
        ),
        turns=OwnerTurnExecutor(writes, no_turn, lambda: now),
        loop=asyncio.get_running_loop(),
    )


def _sample_definitions() -> tuple[OwnerScheduleDefinition, OwnerScheduleDefinition]:
    script_sched = OwnerScheduleDefinition(
        schedule_id=52,
        trigger_kind="every",
        script="print('usage')\n",
        timeout_seconds=120,
        next_launch_at=_SLOT,
        enabled=True,
        run_at=None,
        cron_expr=None,
        interval_seconds=300,
        timezone="UTC",
        secret_env_vars=(),
    )
    wake_sched = OwnerScheduleDefinition(
        schedule_id=103,
        trigger_kind="cron",
        script="print('wake')\n",
        timeout_seconds=60,
        next_launch_at=_SLOT,
        enabled=True,
        run_at=None,
        cron_expr="0 * * * *",
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
        wake=ScheduleWake(agent=AGENT, content="Run machine check"),
    )
    return script_sched, wake_sched


def _install_definitions(node_db: Path) -> None:
    script_sched, wake_sched = _sample_definitions()
    with write_transaction(node_db, darwin=False, timeout_s=2) as conn:
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, script_sched)
        import_owner_schedule(conn, wake_sched)


async def test_bridge_machine_schedules_missing_tables_and_db(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    assert await bridge.list_schedules() == []
    with pytest.raises(LookupError, match="Unknown schedule_id: 52"):
        _ = await bridge.get_schedule(52)

    with suppress(FileNotFoundError):
        bridge.writes.node.node_database.unlink()
    assert await bridge.list_schedules() == []


async def test_bridge_machine_schedules_without_read_metadata(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    _install_definitions(bridge.writes.node.node_database)

    by_id = {row["id"]: row for row in await bridge.list_schedules()}
    assert set(by_id) == {52, 103}
    assert by_id[52]["name"] == "machine-schedule-52"
    assert by_id[52]["source"] == "machine"
    assert by_id[52]["read_only"] is True
    assert by_id[52]["machine"] == "mini"
    assert by_id[52]["target_agent_uuid"] is None
    assert by_id[103]["target_agent_uuid"] == str(AGENT)
    assert by_id[103]["target_alias"] == _AGENT_ALIAS
    assert by_id[103]["message"] == "Run machine check"
    assert await bridge.get_schedule(52) == by_id[52]


async def test_bridge_machine_schedules_with_seeded_metadata_and_read_only_guard(
    tmp_path: Path,
) -> None:
    bridge = _make_bridge(tmp_path)
    node_db = bridge.writes.node.node_database
    _install_definitions(node_db)
    with write_transaction(node_db, darwin=False, timeout_s=2) as conn:
        seed_owner_schedule_reads(
            conn,
            machine="mini",
            owner_agent_id=None,
            generation=0,
            rows=(
                ScheduleReadSeed(
                    id=52,
                    name="meiva_usage:mini",
                    description="Collect codex usage",
                    enabled=True,
                    status="scheduled",
                    last_error=None,
                    created_at=_SLOT - timedelta(days=1),
                    updated_at=_SLOT - timedelta(hours=1),
                    created_by_agent_id=_AGENT_ALIAS,
                    next_launch_at=_SLOT,
                ),
                ScheduleReadSeed(
                    id=103,
                    name="hourly-wake",
                    description=None,
                    enabled=True,
                    status="scheduled",
                    last_error=None,
                    created_at=_SLOT - timedelta(days=1),
                    updated_at=_SLOT - timedelta(hours=1),
                    created_by_agent_id=None,
                    next_launch_at=_SLOT,
                ),
            ),
        )

    seeded_52 = await bridge.get_schedule(52)
    assert seeded_52["name"] == "meiva_usage:mini"
    assert seeded_52["description"] == "Collect codex usage"
    assert seeded_52["creator_alias"] == _AGENT_ALIAS
    assert seeded_52["source"] == "machine"
    assert seeded_52["read_only"] is True

    with pytest.raises(PermissionError, match="read-only machine schedule"):
        _ = await bridge.manage_schedule(52, "disable")
