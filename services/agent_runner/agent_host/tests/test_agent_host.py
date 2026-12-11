from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest

import meiva
from agent.ownership.hosted import admit_record_writer, settle_hosted_runtime
from base.api_contracts.agent_contract import Harness
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.tests.identity_rows import create_agent
from base.lm.harness.base_session import SessionAuthority
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.codex.tests.support import start as start_codex
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.paths import harness_sessions_dir, meiva_home
from meiva.tests.fixtures.pin_agent import pin_agent, pin_no_identity
from services.agent_runner.agent_host.host import AgentHost
from services.agent_runner.agent_host.scheduling.wake_screening import read_stored_config
from services.agent_runner.agent_host.tests.host_policy import assert_sdk_context, configured_policy
from services.agent_runner.agent_host.tests.runtime.host_support import (
    Build,
    BuildWith,
    GatedGraph,
    HostPools,
    Row,
    ScriptedGraph,
)
from services.agent_runner.agent_host.tests.runtime.host_support import (
    event_tap as event_tap,
)
from services.agent_runner.agent_host.tests.runtime.host_support import (
    host_plugin as host_plugin,
)
from services.agent_runner.agent_host.tests.runtime.host_support import (
    host_pools as host_pools,
)
from services.agent_runner.agent_host.tests.runtime.host_support import (
    rig as rig,
)
from services.agent_runner.agent_host.tests.runtime.host_support import (
    wired as wired,
)
from services.agent_runner.agent_host.tests.runtime.host_support import (
    wired_with as wired_with,
)

FIRST_MODEL = "claude-haiku-5-5"
SECOND_MODEL = "claude-opus-5-5"
TURN_TIMEOUT_S = 10


def _add_chat(conn: psycopg.Connection, agent_id: int) -> None:
    conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source) "
        "VALUES (%s, 'hello', 'chat', 'user')",
        (agent_id,),
    )
    conn.commit()


class TestPendingInboundBackstop:
    # meiva:note
    # The scan finds pending chat on this machine, for running and idling agents.
    async def test_pending_scan_includes_running_and_idle_rows(
        self, wired: Build, db_conn: psycopg.Connection
    ) -> None:
        host, _, _ = wired(
            {
                17: Row(status="running"),
                23: Row(status="idling"),
                30: Row(status="running", machine="some-other-box"),
                31: Row(status="idling"),
                32: Row(status="idling"),
                40: Row(status="idling"),
            }
        )
        for agent_id in (17, 23, 30, 31):
            _add_chat(db_conn, agent_id)

        assert sorted(await host.pending_inbound_wakes()) == [17, 23, 31]

    # meiva:note
    # An idling agent on an external harness whose inbox still holds a row claimed for the harness
    # has nothing running to settle it, so the scan wakes it; a running one, a built-in one and a row
    # of another kind are left alone.
    async def test_an_orphaned_harness_claim_wakes_only_an_idling_external_agent(
        self, wired: Build, db_conn: psycopg.Connection
    ) -> None:
        host, _, _ = wired(
            {
                17: Row(status="idling", harness="claude_code"),
                23: Row(status="running", harness="claude_code"),
                30: Row(status="idling", harness="meiva"),
                31: Row(status="idling", harness="claude_code"),
                32: Row(status="idling", harness="claude_code"),
            }
        )
        for agent_id, kind in ((17, "chat"), (23, "chat"), (30, "chat"), (31, "interrupt")):
            db_conn.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at) "
                "VALUES (%s, 'handed over', %s, 'user', 'claimed', now())",
                (agent_id, kind),
            )
        db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at, payload) "
            "VALUES (32, 'still stored by the CLI', 'chat', 'user', 'claimed', now(), "
            "jsonb_build_object('harness_reconcile_deferred', true))"
        )
        db_conn.commit()

        assert await host.pending_inbound_wakes() == [17], (
            "a row the harness still holds undelivered was already asked about"
        )

    # meiva:note
    # A turn pool that cannot be borrowed from leaves the scan unaffected.
    async def test_scan_uses_the_reserved_control_pool(
        self,
        wired_with: BuildWith,
        host_pools: HostPools,
        db_conn: psycopg.Connection,
        db_url: str,
    ) -> None:
        closed = host_pools.workload
        await closed.close()
        host, _, _ = wired_with({17: Row(status="idling")}, ScriptedGraph({}), workload_pool=closed)
        _add_chat(db_conn, 17)

        assert await host.pending_inbound_wakes() == [17]


class TestConcurrentAgentIsolation:
    @pytest.mark.parametrize("sdk_bound", [False, True])
    async def test_two_overlapping_turns_each_see_their_own_everything(
        self,
        wired: Build,
        sdk_bound: bool,
        machine_identity: MachineIdentityReader,
    ) -> None:
        if sdk_bound:
            pin_agent(999)
        else:
            pin_no_identity()
        rows = {
            11: Row(
                pending_chat="Start work",
                overlay={"llm_model": FIRST_MODEL, "marker": "plug-for-11"},
            ),
            22: Row(
                pending_chat="Start work",
                overlay={"llm_model": SECOND_MODEL, "marker": "plug-for-22"},
            ),
        }
        host, graph, _ = wired(
            rows,
        )
        graph.gate(11)
        graph.gate(22)

        child_context = getattr(meiva, "context", None)
        assert_sdk_context(child_context, bound=sdk_bound)
        t1 = asyncio.create_task(host.run_turn(11))
        t2 = asyncio.create_task(host.run_turn(22))
        await asyncio.wait_for(graph.arrival(11).wait(), TURN_TIMEOUT_S)
        await asyncio.wait_for(graph.arrival(22).wait(), TURN_TIMEOUT_S)

        assert_sdk_context(child_context, bound=sdk_bound)
        graph.gates[11].set()
        graph.gates[22].set()
        await asyncio.wait_for(asyncio.gather(t1, t2), TURN_TIMEOUT_S)
        assert_sdk_context(child_context, bound=sdk_bound)

        seen = {o.agent_id: o for o in graph.observations}
        assert set(seen) == {11, 22}, "identity must not leak between concurrent turns"
        assert seen[11].machine is machine_identity
        assert seen[22].machine is machine_identity
        assert seen[11].model == FIRST_MODEL
        assert seen[22].model == SECOND_MODEL
        assert seen[11].plugin_marker == "plug-for-11"
        assert seen[22].plugin_marker == "plug-for-22"
        assert seen[11].served_model == FIRST_MODEL
        assert seen[22].served_model == SECOND_MODEL
        assert seen[11].publisher_running
        assert seen[22].publisher_running

    async def test_nothing_leaks_after_a_turn_ends(
        self,
        wired: Build,
    ) -> None:
        host, _, _ = wired(
            {11: Row(pending_chat="Start work", overlay={"llm_model": FIRST_MODEL})},
        )
        child_context = getattr(meiva, "context", None)
        await asyncio.wait_for(host.run_turn(11), TURN_TIMEOUT_S)
        assert getattr(meiva, "context", None) is child_context


async def test_host_recovers_an_opened_session_and_then_a_late_parent_return(
    wired_with: BuildWith,
    db_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    agent_id = create_agent(db_conn)
    session = "01a1cefe-1b10-7702-84c6-59faba75cdf8"
    policy = configured_policy(harness_environ={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path)})
    graph = GatedGraph()
    first, _, _ = wired_with(
        {agent_id: Row(status="idling", harness="codex")}, graph, policy=policy
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'codex','birth') ON CONFLICT (agent_id,seq) DO UPDATE SET harness='codex'",
        (agent_id,),
    )
    _add_chat(db_conn, agent_id)
    provider, prefix, parent_reply = _recorded_open(tmp_path, session)
    registry = FileSessionRegistry(harness_sessions_dir(home=meiva_home()))
    stored = await read_stored_config(first._control_pool, agent_id)
    assert stored is not None
    incarnation = await first._claim_runtime(agent_id, stored.fingerprint)
    assert incarnation is not None
    try:
        _ = db_conn.execute("DELETE FROM inbound_messages WHERE agent_id=%s", (agent_id,))
        db_conn.commit()
        assert await first._record_recovery.before_turn(incarnation, Harness.CODEX)
        binding_id = _launch_intent(db_conn, agent_id)
        authority = first._record_recovery.session_authority(incarnation)
        await _provider_generation(tmp_path, registry, agent_id, session, 1, authority=authority)
        assert await settle_hosted_runtime(first._control_pool, incarnation, bus=first._bus)
    finally:
        await first.aclose()

    idle = GatedGraph()
    idle.release.set()
    resumed, _, _ = wired_with({}, idle, policy=policy)
    assert await resumed.pending_inbound_wakes() == []
    await resumed._record_recovery.recover_once()
    _assert_identified_launch(db_conn, binding_id, session)
    await _prove_other_session_is_refused(resumed, db_conn, binding_id, registry, agent_id)
    await _provider_generation(tmp_path, registry, agent_id, session, 2)
    provider.parent.mkdir(parents=True)
    _ = provider.write_bytes(prefix)
    _scan_now(db_conn, binding_id)
    assert await resumed.pending_inbound_wakes() == []
    await resumed._record_recovery.recover_once()
    offset = provider.stat().st_size
    with provider.open("ab") as file:
        _ = file.write(parent_reply)
    _scan_now(db_conn, binding_id)

    cold, _, _ = wired_with({}, idle, policy=policy)
    assert await cold.pending_inbound_wakes() == []
    await cold._record_recovery.recover_once()
    _assert_recovered_return(db_conn, binding_id, agent_id, offset, provider.stat().st_size)
    assert resumed.stats.turns_started == cold.stats.turns_started == 0
    assert db_conn.execute(
        "SELECT status, runtime_owner FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("idling", cold.runtime_owner)
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE agent_id=%s AND event_name='status_change'",
        (agent_id,),
    ).fetchone() == (2,)


def _recorded_open(tmp_path: Path, session: str) -> tuple[Path, bytes, bytes]:
    fixture = (
        Path(__file__).resolve().parents[4]
        / "base/lm/harness/codex/transcript/tests/fixtures/subagent/rollout.jsonl"
    )
    *start, reply = fixture.read_bytes().splitlines(keepends=True)
    rollout = tmp_path / "sessions/2026/11/30" / f"rollout-recorded-{session}.jsonl"
    return rollout, b"".join(start), reply


async def _prove_other_session_is_refused(
    host: AgentHost,
    conn: psycopg.Connection,
    binding_id: object,
    registry: FileSessionRegistry,
    agent_id: int,
) -> None:
    record = registry.load(agent_id, harness="codex")
    assert record is not None
    try:
        registry.save(replace(record, session_id="different-session", generation=2))
        _scan_now(conn, binding_id)
        await host._record_recovery.recover_once()
        _assert_identified_launch(conn, binding_id, record.session_id)
    finally:
        registry.save(record)


async def _provider_generation(
    tmp_path: Path,
    registry: FileSessionRegistry,
    agent_id: int,
    session: str,
    generation: int,
    *,
    authority: SessionAuthority | None = None,
) -> None:
    provider = await start_codex(
        tmp_path,
        server=FakeAppServer(thread_id=session),
        registry=registry,
        agent_id=agent_id,
        authority=authority,
    )
    await provider.stop()
    record = registry.load(agent_id, harness="codex")
    assert record is not None and (record.session_id, record.generation) == (session, generation)


def _assert_identified_launch(conn: psycopg.Connection, binding_id: object, session: str) -> None:
    assert conn.execute(
        "SELECT state, session_id, process_generation FROM runtime_record_bindings "
        "WHERE binding_id=%s",
        (binding_id,),
    ).fetchone() == ("launch_pending", session, 1)
    conn.commit()


def _scan_now(conn: psycopg.Connection, binding_id: object) -> None:
    _ = conn.execute(
        "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE binding_id=%s",
        (binding_id,),
    )
    conn.commit()


def _launch_intent(conn: psycopg.Connection, agent_id: int) -> object:
    row = conn.execute(
        "SELECT binding_id, state, session_id FROM runtime_record_bindings WHERE agent_id=%s",
        (agent_id,),
    ).fetchone()
    assert row is not None and row[1:] == ("launch_pending", None)
    conn.commit()
    return row[0]


def _assert_recovered_return(
    conn: psycopg.Connection,
    binding_id: object,
    agent_id: int,
    offset: int,
    end: int,
) -> None:
    row = conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent_id,)
    ).fetchone()
    assert row == (0,)
    assert conn.execute(
        "SELECT count(*) FROM runtime_source_facts WHERE binding_id=%s AND source_offset=%s",
        (binding_id, offset),
    ).fetchone() == (1,)
    assert conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding_id,),
    ).fetchone() == (end,)
    assert conn.execute(
        "SELECT count(*) FROM runtime_record_refresh_intents WHERE binding_id=%s",
        (binding_id,),
    ).fetchone() == (0,)
    conn.commit()


async def test_a_malformed_launch_registry_does_not_block_other_records(
    wired: Build,
    db_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    damaged, valid, inbox = (create_agent(db_conn) for _ in range(3))
    policy = configured_policy(harness_environ={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path)})
    host, _, _ = wired(
        {
            damaged: Row(status="idling", harness="codex"),
            valid: Row(status="idling", harness="codex"),
            inbox: Row(status="idling"),
        },
        policy=policy,
    )
    for agent_id in (damaged, valid):
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'codex','birth')",
            (agent_id,),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,harness,machine,placement_revision,process_generation,state) "
            "VALUES (gen_random_uuid(),%s,0,'codex','this-box',0,1,'launch_pending')",
            (agent_id,),
        )
    _add_chat(db_conn, inbox)
    registry = FileSessionRegistry(harness_sessions_dir(home=meiva_home()))
    corrupt = registry.path(damaged, "codex")
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    _ = corrupt.write_text("[]", encoding="utf-8")
    try:
        registry.save(SessionRecord(valid, "recorded", str(tmp_path), "codex", "", "", "codex", 1))
        assert await host.pending_inbound_wakes() == [inbox]
        await host._record_recovery.recover_once()
        assert db_conn.execute(
            "SELECT agent_id, session_id FROM runtime_record_bindings "
            "WHERE agent_id=ANY(%s) ORDER BY agent_id",
            ([damaged, valid],),
        ).fetchall() == [(damaged, None), (valid, "recorded")]
    finally:
        corrupt.unlink(missing_ok=True)
        registry.delete_harnesses(valid, ("codex",))


async def test_an_agent_whose_recovery_raises_is_skipped_and_retried(
    wired: Build,
    db_conn: psycopg.Connection,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    poisoned, valid = create_agent(db_conn), create_agent(db_conn)
    home = tmp_path / "host-home"
    policy = configured_policy(harness_environ={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path)})
    host, _, _ = wired(
        {
            poisoned: Row(status="idling", harness="codex"),
            valid: Row(status="idling", harness="codex"),
        },
        policy=policy,
        home=home,
    )
    for agent_id in (poisoned, valid):
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'codex','birth')",
            (agent_id,),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,harness,machine,placement_revision,process_generation,state) "
            "VALUES (gen_random_uuid(),%s,0,'codex','this-box',0,1,'launch_pending')",
            (agent_id,),
        )
    db_conn.commit()
    damaged_lock = home / "transfer-generations" / f"{poisoned}.lock"
    damaged_lock.mkdir(parents=True)
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    try:
        for agent_id in (poisoned, valid):
            registry.save(
                SessionRecord(agent_id, "recorded", str(tmp_path), "codex", "", "", "codex", 1)
            )
        await host._record_recovery.recover_once()
        _scan_all_now(db_conn, [poisoned, valid])
        await host._record_recovery.recover_once()
        assert db_conn.execute(
            "SELECT agent_id, session_id, process_generation FROM runtime_record_bindings "
            "WHERE agent_id=ANY(%s) ORDER BY agent_id",
            ([poisoned, valid],),
        ).fetchall() == [(poisoned, None, 1), (valid, "recorded", 1)]
        skipped = [r.getMessage() for r in caplog.records if "skipped this pass" in r.getMessage()]
        assert len(skipped) == 2
        assert all(
            m.startswith(f"[record-recovery] agent {poisoned} skipped this pass: IsADirectoryError")
            for m in skipped
        )
    finally:
        damaged_lock.rmdir()
        registry.delete_harnesses(poisoned, ("codex",))
        registry.delete_harnesses(valid, ("codex",))


async def test_attach_connection_failure_defers_background_but_foreground_turn_continues(
    wired: Build,
    db_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    agent = create_agent(db_conn)
    policy = configured_policy(harness_environ={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path)})
    host, _, _ = wired({agent: Row(status="idling", harness="codex")}, policy=policy)
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'codex','birth')",
        (agent,),
    )
    _ = db_conn.execute(
        "INSERT INTO runtime_record_bindings "
        "(binding_id,agent_id,epoch,harness,machine,placement_revision,process_generation,state) "
        "VALUES (gen_random_uuid(),%s,0,'codex','this-box',0,1,'launch_pending')",
        (agent,),
    )
    _ = db_conn.execute("""
        CREATE FUNCTION fail_attach_connection() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE SQLSTATE '08006' USING MESSAGE = 'attachment connection unavailable';
        END; $$;
        CREATE TRIGGER fail_attach_connection BEFORE UPDATE ON runtime_record_bindings
        FOR EACH ROW WHEN (OLD.session_id IS NULL AND NEW.session_id IS NOT NULL)
        EXECUTE FUNCTION fail_attach_connection();
        """)
    db_conn.commit()
    registry = FileSessionRegistry(harness_sessions_dir(home=meiva_home()))
    registry.save(SessionRecord(agent, "recorded", str(tmp_path), "codex", "", "", "codex", 1))
    try:
        with pytest.raises(psycopg.OperationalError, match="attachment connection unavailable"):
            await host._record_recovery.recover_once()

        incarnation = await admit_record_writer(
            host._control_pool, agent, "this-box", host._owner, home=meiva_home()
        )
        assert incarnation is not None
        assert await host._record_recovery.before_turn(incarnation, Harness.CODEX)
        assert db_conn.execute(
            "SELECT session_id FROM runtime_record_bindings WHERE agent_id=%s",
            (agent,),
        ).fetchone() == (None,)
    finally:
        db_conn.rollback()
        _ = db_conn.execute("DROP TRIGGER fail_attach_connection ON runtime_record_bindings")
        _ = db_conn.execute("DROP FUNCTION fail_attach_connection()")
        db_conn.commit()
        registry.delete_harnesses(agent, ("codex",))


def _scan_all_now(conn: psycopg.Connection, agents: list[int]) -> None:
    _ = conn.execute(
        "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=ANY(%s)",
        (agents,),
    )
    conn.commit()
