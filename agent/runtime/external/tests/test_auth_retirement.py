# meiva:link base/agents/docs/harness/availability.md

from __future__ import annotations

import os
import random

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.ownership.tests.ownership_support import agent_row
from agent.runtime.external.auth_retirement import auth_allows_foreground
from base.agents.context import MeivaContext
from base.agents.recovery.breaker import HALT_REASON_HARNESS_AUTH, record_harness_halt
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.machine import MachineFacts
from base.lm.harness import HarnessBridge
from base.lm.harness.engine import CredentialAuthority
from base.lm.harness.registration import SecureRandom

_MACHINE = "claim-test"


class _Authority:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.asked: list[str | None] = []

    async def revision(self) -> str | None:
        return None

    async def verify(self, previous: str | None) -> str | None:
        self.asked.append(previous)
        return self.answer


def _receipt(revision: str | None, *, isolated: bool = True) -> dict[str, object]:
    return {
        "target": {
            "runtime_generation": "1",
            "process_generation": 3,
            "session_id": "session-1",
            "turn_id": None,
            "credential_revision": revision,
            "harness": Harness.CLAUDE_CODE.value,
        },
        "machine": _MACHINE,
        "closed": True,
        "close": {
            "session_id": "session-1",
            "generation": 3,
            "isolated": isolated,
            "exit_code": 1,
            "residue": [],
        },
    }


def _context(pool: AsyncConnectionPool, agent_id: int, authority: _Authority) -> MeivaContext:
    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        agent_id,
        lambda _: (_ for _ in ()).throw(AssertionError("admission must not open a session")),
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    bridge.credential_authority = CredentialAuthority(authority.revision, authority.verify)
    return MeivaContext(
        ops_pool=pool,
        harness=Harness.CLAUDE_CODE,
        harness_bridge=bridge,
        machine=MachineFacts.of(name=_MACHINE, role="agent-runner"),
    )


async def _halted(
    db_conn: psycopg.Connection, pool: AsyncConnectionPool, receipt: dict[str, object]
) -> int:
    agent_id = agent_row(db_conn)
    async with pool.connection() as conn, conn.transaction():
        await record_harness_halt(conn, agent_id, HALT_REASON_HARNESS_AUTH)
    _ = db_conn.execute(
        "UPDATE agents_meta SET harness_auth_retirement=%s WHERE id=%s", (Jsonb(receipt), agent_id)
    )
    db_conn.commit()
    return agent_id


def _halt_reason(db_conn: psycopg.Connection, agent_id: int) -> object:
    row: tuple[object, ...] | None = db_conn.execute(
        "SELECT last_permanent_reject_reason FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone()
    db_conn.commit()
    assert row is not None
    return row[0]


async def test_a_target_without_a_fingerprint_clears_once_the_login_is_confirmed(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    agent_id = await _halted(db_conn, aops_pool, _receipt(None))
    authority = _Authority("signed-in-again")

    assert await auth_allows_foreground(_context(aops_pool, agent_id, authority), agent_id)

    assert authority.asked == [None]
    assert _halt_reason(db_conn, agent_id) is None


async def test_a_target_without_a_fingerprint_stays_halted_while_no_login_is_confirmed(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    agent_id = await _halted(db_conn, aops_pool, _receipt(None))
    authority = _Authority(None)

    assert not await auth_allows_foreground(_context(aops_pool, agent_id, authority), agent_id)

    assert authority.asked == [None]
    assert _halt_reason(db_conn, agent_id) == HALT_REASON_HARNESS_AUTH


async def test_the_failed_credential_itself_never_clears_the_halt(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    agent_id = await _halted(db_conn, aops_pool, _receipt("failed-revision"))
    authority = _Authority("failed-revision")

    assert not await auth_allows_foreground(_context(aops_pool, agent_id, authority), agent_id)

    assert authority.asked == ["failed-revision"]
    assert _halt_reason(db_conn, agent_id) == HALT_REASON_HARNESS_AUTH


async def test_a_process_not_proven_gone_is_never_asked_about(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    agent_id = await _halted(db_conn, aops_pool, _receipt(None, isolated=False))
    authority = _Authority("signed-in-again")

    assert not await auth_allows_foreground(_context(aops_pool, agent_id, authority), agent_id)

    assert authority.asked == []
    assert _halt_reason(db_conn, agent_id) == HALT_REASON_HARNESS_AUTH
