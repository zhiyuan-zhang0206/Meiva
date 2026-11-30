import asyncio
import contextlib
import tempfile
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
import pytest
from langchain_core.messages import SystemMessage
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.graph.claim.node import settle_claimed_batch
from agent.graph.claim.tests.claim_support import make_runtime
from agent.ownership.hosted import apply_hosted_lifecycle, stamp_turn_fatal
from agent.ownership.tests.ownership_support import (
    BusTap,
    PublicationDefectBus,
    admit_owner,
    agent_row,
    insert_lifecycle_command,
)
from agent.state import AgentState
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.config import settings
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.lost_ack import AsyncLostAckPool
from base.events.live.bus import EventBus, EventBusConfig
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.paths import chrome_mcp_socket, meiva_home
from services.agent_runner.agent_host.invocation.completion_decisions import (
    restart_resumes_turn,
)
from services.agent_runner.agent_host.lifecycle.shells import (
    apply_lifecycle_command,
    reap_and_announce_corpses,
)


async def _claimed_terminate(
    conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    *,
    kill_shells: bool,
) -> RuntimeIncarnation:
    agent_id = agent_row(conn)
    owner = await admit_owner(pool, agent_id, database_gate=database_gate)
    insert_lifecycle_command(
        conn, agent_id, "terminate", {"kill_all_shell_sessions": True} if kill_shells else None
    )
    conn.execute("UPDATE agents_meta SET session_index=7 WHERE id=%s", (agent_id,))
    conn.commit()
    await claim_inbound_batch(pool, agent_id, incarnation=owner)
    return owner


def _unavailable_shell_cleanup_failures(records: LogRecords, agent_id: int) -> list[str]:
    return [
        message
        for message in records.messages()
        if "terminate could not kill shell sessions below" in message
        and f"of agent {agent_id}" in message
    ]


def _browser_release_attempts(records: LogRecords, agent_id: int) -> list[str]:
    return [m for m in records.messages("DEBUG") if f"agent {agent_id} browser-page release" in m]


@pytest.mark.parametrize(
    ("lose_commit_ack", "fail_readback"), [(False, False), (True, False), (True, True)]
)
async def test_a_terminate_retains_shell_recovery_evidence_when_the_service_is_unavailable(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    bus_tap: BusTap,
    loguru_records: LogRecords,
    lose_commit_ack: bool,
    fail_readback: bool,
    *,
    database_gate: ProcessDbGate,
) -> None:
    owner = await _claimed_terminate(db_conn, aops_pool, database_gate, kill_shells=True)
    await bus_tap.agent_updated_ids()

    faults = AsyncLostAckPool(aops_pool, fail_readback=fail_readback)
    kind = await apply_lifecycle_command(
        faults if lose_commit_ack else aops_pool,
        owner,
        bus=event_bus,
        resume_turn=False,
        home=meiva_home(),
    )

    assert faults.lost == lose_commit_ack and faults.readback_failed == fail_readback
    assert kind == "terminate"
    assert await bus_tap.agent_updated_ids() == [owner.agent_id]
    assert len(_browser_release_attempts(loguru_records, owner.agent_id)) == 1
    assert len(_unavailable_shell_cleanup_failures(loguru_records, owner.agent_id)) == 1


async def test_a_terminate_without_the_legacy_flag_retains_unconfirmed_shell_ttls(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    loguru_records: LogRecords,
    *,
    database_gate: ProcessDbGate,
) -> None:
    owner = await _claimed_terminate(db_conn, aops_pool, database_gate, kill_shells=False)
    db_conn.execute(
        "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) "
        "VALUES (%s, 3, now() + interval '1 hour')",
        (owner.agent_id,),
    )
    db_conn.commit()

    kind = await apply_lifecycle_command(
        aops_pool, owner, bus=event_bus, resume_turn=False, home=meiva_home()
    )

    assert kind == "terminate"
    assert len(_browser_release_attempts(loguru_records, owner.agent_id)) == 1
    assert len(_unavailable_shell_cleanup_failures(loguru_records, owner.agent_id)) == 1
    assert db_conn.execute(
        "SELECT count(*) FROM agent_shell_ttls WHERE agent_id = %s", (owner.agent_id,)
    ).fetchone() == (1,)


async def test_a_restart_owes_no_cleanup(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    loguru_records: LogRecords,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    insert_lifecycle_command(db_conn, agent_id, "restart")
    await claim_inbound_batch(aops_pool, agent_id, incarnation=owner)

    kind = await apply_lifecycle_command(
        aops_pool, owner, bus=event_bus, resume_turn=False, home=meiva_home()
    )

    assert kind == "restart"
    assert _browser_release_attempts(loguru_records, agent_id) == []


async def test_nothing_claimed_applies_and_cleans_nothing(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    loguru_records: LogRecords,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)

    assert (
        await apply_lifecycle_command(
            aops_pool, owner, bus=event_bus, resume_turn=False, home=meiva_home()
        )
        is None
    )
    assert _browser_release_attempts(loguru_records, agent_id) == []


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("unknown event bus defect"), asyncio.CancelledError("publication cancelled")],
    ids=["error", "cancelled"],
)
async def test_a_publication_failure_still_releases_pages_and_attempts_shell_recovery_and_is_raised(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    loguru_records: LogRecords,
    failure: BaseException,
    *,
    database_gate: ProcessDbGate,
) -> None:
    owner = await _claimed_terminate(db_conn, aops_pool, database_gate, kill_shells=True)

    with pytest.raises(type(failure)) as caught:
        await apply_lifecycle_command(
            aops_pool,
            owner,
            bus=PublicationDefectBus(failure),
            resume_turn=False,
            home=meiva_home(),
        )

    assert caught.value is failure
    assert len(_browser_release_attempts(loguru_records, owner.agent_id)) == 1
    assert len(_unavailable_shell_cleanup_failures(loguru_records, owner.agent_id)) == 1
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (owner.agent_id,)
    ).fetchone() == ("terminated",)


# meiva:note
# A Redis listener that accepts a PUBLISH write and never replies, like a stuck subscriber
# channel: `asked` is set once the publication bytes arrive, so the test can cancel the
# termination while it is waiting.
@asynccontextmanager
async def hung_redis_publication() -> AsyncGenerator[tuple[EventBus, asyncio.Event]]:
    asked = asyncio.Event()
    release = asyncio.Event()
    writers: list[asyncio.StreamWriter] = []

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        try:
            with contextlib.suppress(ConnectionError):
                await reader.read(1)
                asked.set()
                await release.wait()
        finally:
            writer.close()

    server = await asyncio.start_server(hold, host="127.0.0.1", port=0)
    try:
        port = server.sockets[0].getsockname()[1]
        bus = EventBus(
            EventBusConfig(
                redis_url=f"redis://127.0.0.1:{port}",
                events_channel="test",
                publish_attempt_timeout_s=60.0,
            ),
            rng=seeded_rng(),
            timers=SYSTEM_TIMERS,
        )
        yield bus, asked
    finally:
        release.set()
        for writer in writers:
            writer.close()
        server.close()
        await server.wait_closed()


async def test_a_cancelled_publication_still_releases_pages_and_attempts_shell_recovery(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    loguru_records: LogRecords,
    *,
    database_gate: ProcessDbGate,
) -> None:
    _ = event_bus
    owner = await _claimed_terminate(db_conn, aops_pool, database_gate, kill_shells=True)
    async with hung_redis_publication() as (bus, asked):
        task = asyncio.create_task(
            apply_lifecycle_command(aops_pool, owner, bus=bus, resume_turn=False, home=meiva_home())
        )
        await asyncio.wait_for(asked.wait(), 5)
        task.cancel("publication wait cancelled")
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(task, 5)

    assert len(_unavailable_shell_cleanup_failures(loguru_records, owner.agent_id)) == 1
    assert [m for m in loguru_records.messages() if "browser-page release" in m]
    assert getattr(caught.value, "__notes__", []) == []


# meiva:note
# A home whose browser-service socket path fits AF_UNIX (about 104 bytes; pytest's tmp_path is
# longer), so the release dials a real listener.
@pytest.fixture
def short_home() -> Generator[Path]:
    with tempfile.TemporaryDirectory(prefix="meiva-lc-", dir="/tmp") as name:
        yield Path(name)


# meiva:note
# The home's browser service as a real unix socket that takes the release request and never
# answers, so the release genuinely blocks until the caller is cancelled. `asked` is set once
# the request arrived.
@asynccontextmanager
async def hung_browser_service(home: Path) -> AsyncGenerator[asyncio.Event]:
    path = chrome_mcp_socket(home, settings.services.browser_cdp_port)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    asked = asyncio.Event()

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()
            asked.set()
            await reader.read()
        finally:
            writer.close()

    server = await asyncio.start_unix_server(hold, path=str(path))
    try:
        yield asked
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize(
    "publication",
    [None, RuntimeError("publication failed"), asyncio.CancelledError("publication cancelled")],
    ids=["published", "error", "cancelled"],
)
async def test_a_cancelled_browser_release_still_attempts_shell_recovery_and_raises_the_first_failure(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    loguru_records: LogRecords,
    short_home: Path,
    publication: BaseException | None,
    *,
    database_gate: ProcessDbGate,
) -> None:
    owner = await _claimed_terminate(db_conn, aops_pool, database_gate, kill_shells=True)
    bus = event_bus if publication is None else PublicationDefectBus(publication)

    async with hung_browser_service(short_home) as asked:
        task = asyncio.create_task(
            apply_lifecycle_command(aops_pool, owner, bus=bus, resume_turn=False, home=short_home)
        )
        await asyncio.wait_for(asked.wait(), 5)
        task.cancel("browser wait cancelled")
        expected = asyncio.CancelledError if publication is None else type(publication)
        with pytest.raises(expected) as caught:
            await asyncio.wait_for(task, 5)

    assert len(_unavailable_shell_cleanup_failures(loguru_records, owner.agent_id)) == 1
    notes = getattr(caught.value, "__notes__", [])
    if publication is None:
        assert notes == []
    else:
        assert caught.value is publication
        assert [note.split(":")[0] for note in notes] == ["Post-commit browser cleanup also failed"]
        assert [m for m in loguru_records.messages("ERROR") if "browser cleanup also failed" in m]


async def test_a_reaped_corpse_is_announced_and_its_pages_released_with_shell_ttls_retained(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    bus_tap: BusTap,
    loguru_records: LogRecords,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', runtime_generation=NULL, runtime_owner=NULL, "
        "last_turn_fatal_at = now() - interval '1 hour', session_index=1 WHERE id=%s",
        (owner.agent_id,),
    )
    db_conn.execute(
        "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) "
        "VALUES (%s, 0, now() + interval '1 hour')",
        (owner.agent_id,),
    )
    db_conn.commit()
    await bus_tap.agent_updated_ids()

    reaped = await reap_and_announce_corpses(
        aops_pool, "claim-test", bus=event_bus, home=meiva_home()
    )

    assert [corpse.agent_id for corpse in reaped] == [agent_id]
    assert await bus_tap.agent_updated_ids() == [agent_id]
    assert len(_browser_release_attempts(loguru_records, agent_id)) == 1
    assert len(_unavailable_shell_cleanup_failures(loguru_records, agent_id)) == 1
    assert db_conn.execute(
        "SELECT count(*) FROM agent_shell_ttls WHERE agent_id = %s", (agent_id,)
    ).fetchone() == (1,)


async def test_a_publication_defect_does_not_stop_the_next_corpse_from_being_released(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    loguru_records: LogRecords,
) -> None:
    corpses = [agent_row(db_conn), agent_row(db_conn)]
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', last_turn_fatal_at = now() - interval '1 hour' "
        "WHERE id = ANY(%s)",
        (corpses,),
    )
    db_conn.commit()

    reaped = await reap_and_announce_corpses(
        aops_pool,
        "claim-test",
        bus=PublicationDefectBus(RuntimeError("unknown bus defect")),
        home=meiva_home(),
    )

    assert sorted(corpse.agent_id for corpse in reaped) == sorted(corpses)
    assert [
        r["extra"]["agent_id"] for r in loguru_records.events("corpse_reaper_publish_failed")
    ] == [corpse.agent_id for corpse in reaped]
    for corpse in reaped:
        assert len(_browser_release_attempts(loguru_records, corpse.agent_id)) == 1


# meiva:note
# The host's own restart of a turn that died with the process: the claim reads the corpse marker
# the host stamped, so the apply queues the note that resumes the agent. Operators' restarts and
# agents whose turn finished are unchanged.
# The next host's first invocation claims a pending restart (`halted` is how `fresh_input` starts it)
# and the host applies it the way `finish_completed_invocation` does. Returns the notes the apply
# queued for the agent.
async def _restart_notes(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    source: str,
    crashed: bool,
    database_gate: ProcessDbGate,
) -> list[str]:
    agent_id = agent_row(db_conn)
    incarnation = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    if crashed:
        assert (await stamp_turn_fatal(aops_pool, incarnation)).applied
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source) "
        "VALUES (%s, '', 'restart', %s)",
        (agent_id, source),
    )
    db_conn.commit()
    batch = await claim_inbound_batch(aops_pool, agent_id, incarnation=incarnation)
    update = (
        await settle_claimed_batch(
            make_runtime(ops_pool=aops_pool, database_gate=database_gate).context,
            AgentState(messages=[SystemMessage(content="prompt")], halted=True),
            agent_id,
            batch,
        )
    ).update
    assert update is not None
    applied = await apply_hosted_lifecycle(
        aops_pool,
        incarnation,
        resume_turn=restart_resumes_turn(dict(update)),  # pyright: ignore[reportArgumentType]
    )
    assert applied is not None
    return [
        content
        for (content,) in db_conn.execute(
            "SELECT content FROM inbound_messages WHERE agent_id=%s AND kind='system_note' "
            "AND status='pending' AND payload->>'note_tag'='lifecycle_restart'",
            (agent_id,),
        ).fetchall()
    ]


async def test_the_hosts_restart_of_a_turn_that_died_with_it_queues_the_note_that_resumes_it(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, *, database_gate: ProcessDbGate
) -> None:
    [note] = await _restart_notes(
        db_conn, aops_pool, source="system:restart", crashed=True, database_gate=database_gate
    )

    assert "while your turn was unfinished" in note


async def test_the_hosts_restart_of_an_agent_whose_turn_finished_queues_no_note(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, *, database_gate: ProcessDbGate
) -> None:
    assert (
        await _restart_notes(
            db_conn,
            aops_pool,
            source="system:restart",
            crashed=False,
            database_gate=database_gate,
        )
        == []
    )


async def test_an_operators_restart_of_a_crashed_agent_queues_no_note(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, *, database_gate: ProcessDbGate
) -> None:
    assert (
        await _restart_notes(
            db_conn, aops_pool, source="user", crashed=True, database_gate=database_gate
        )
        == []
    )
