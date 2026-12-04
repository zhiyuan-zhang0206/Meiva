from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from random import SystemRandom
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.epochs.extent import extent_reader_at
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.messages.harness_input_key import row_input_key
from base.agents.runtime_events.model import EffectKind
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db import Database, create_agent
from base.events.live.bus import EventBus
from base.lm.harness import TextDelta, TurnCompleted, TurnOrigin, TurnStarted, Usage
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.paths import harness_sessions_dir
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts
from services.agent_runner.agent_host.timeline.runtime_timeline_effects import (
    publication_settler,
    reconcile_effects,
)

_MACHINE = "switch-timeline-test"
_STAMP = datetime(2026, 12, 4, 5, 0, tzinfo=UTC).isoformat()


def _claude_path(home: Path, workspace: Path, session_id: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    return home / ".claude" / "projects" / slug / f"{session_id}.jsonl"


def _agy_path(home: Path, session_id: str) -> Path:
    return (
        home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / session_id
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )


def _append_claude_turn(
    path: Path,
    *,
    input_key: str,
    input_text: str,
    reply_text: str,
    turn_tag: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = []
    if not path.exists() or path.stat().st_size == 0:
        rows.append({"type": "last-prompt"})
    rows.extend(
        [
            {
                "type": "user",
                "uuid": wire_id("claude_code", input_key),
                "timestamp": _STAMP,
                "promptId": f"prompt-{turn_tag}",
                "message": {"role": "user", "content": input_text},
            },
            {
                "type": "assistant",
                "uuid": f"asst-{turn_tag}",
                "timestamp": _STAMP,
                "apiBlockIndex": 0,
                "message": {
                    "id": f"msg-{turn_tag}",
                    "role": "assistant",
                    "model": "claude-fable-5-2",
                    "content": [{"type": "text", "text": reply_text}],
                },
            },
        ]
    )
    with path.open("ab") as handle:
        _ = handle.write(("".join(dumps(row) + "\n" for row in rows)).encode("utf-8"))


def _append_agy_turn(
    path: Path,
    *,
    input_key: str,
    input_text: str,
    reply_text: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        header = (
            dumps({"type": "PLANNER_RESPONSE", "status": "GENERATING", "created_at": _STAMP}) + "\n"
        )
        _ = path.write_bytes(header.encode("utf-8"))
    offset = path.stat().st_size
    user_row = (
        dumps(
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _STAMP,
                "content": input_text,
            }
        )
        + "\n"
    )
    reply_row = (
        dumps(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _STAMP,
                "content": reply_text,
            }
        )
        + "\n"
    )
    with path.open("ab") as handle:
        _ = handle.write((user_row + reply_row).encode("utf-8"))
    ledger = inputs_path(path)
    record_sent_input(
        ledger,
        key=input_key,
        min_offset=offset,
        text_sha256=text_sha256(input_text),
        image_count=0,
    )
    record_bound_inputs(ledger, {offset: input_key})


def _insert_claimed_chat(db_conn: psycopg.Connection, agent_id: int, content: str) -> str:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'chat', 'user', 'claimed', %s, %s) RETURNING id",
            (agent_id, content, _STAMP, _STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row_input_key(row[0], None)


def _completed(turn_id: str, session_id: str, generation: int) -> TurnCompleted:
    return TurnCompleted(
        turn_id=turn_id,
        session_id=session_id,
        text="done",
        subtype="success",
        is_error=False,
        interrupted=False,
        stop_reason="end_turn",
        num_turns=1,
        duration_ms=50,
        usage=Usage(),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
        generation=generation,
    )


def _create_stream_agent(
    db_conn: psycopg.Connection,
    *,
    harness: Harness,
    mode: UserDeliveryMode = UserDeliveryMode.PREFIX,
) -> int:
    agent = create_agent(db_conn)
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness,birth_config) "
            "VALUES (%s,'idling',%s,%s,jsonb_build_object('user_delivery_mode',%s::text))",
            (agent, _MACHINE, harness.value, mode.value),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,%s,'birth')",
            (agent, harness.value),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, uuid4()),
        )
    return agent


@dataclass(frozen=True, slots=True)
class _SwitchEnv:
    db_conn: psycopg.Connection
    aops_pool: AsyncConnectionPool
    database: Database
    event_bus: EventBus
    home: Path
    meiva_home: Path
    workspace: Path
    environ: dict[str, str]
    recovery: HostRecordRecovery
    registry: FileSessionRegistry
    agy_session: str
    claude_session: str

    @classmethod
    def build(
        cls,
        db_conn: psycopg.Connection,
        aops_pool: AsyncConnectionPool,
        database: Database,
        event_bus: EventBus,
        tmp_path: Path,
    ) -> _SwitchEnv:
        home = tmp_path / "home"
        meiva_home = tmp_path / "meiva"
        workspace = tmp_path / "ws"
        home.mkdir()
        meiva_home.mkdir()
        workspace.mkdir()
        environ = {"HOME": str(home)}
        registry = FileSessionRegistry(harness_sessions_dir(home=meiva_home))
        recovery = HostRecordRecovery(
            aops_pool,
            event_bus,
            registry,
            home=meiva_home,
            environ=environ,
            machine=_MACHINE,
            rng=SecureRandom(SystemRandom()),
            runtime_owner=uuid4(),
            delivery_mode=UserDeliveryMode.PREFIX,
        )
        return cls(
            db_conn=db_conn,
            aops_pool=aops_pool,
            database=database,
            event_bus=event_bus,
            home=home,
            meiva_home=meiva_home,
            workspace=workspace,
            environ=environ,
            recovery=recovery,
            registry=registry,
            agy_session=str(uuid4()),
            claude_session=str(uuid4()),
        )

    def session_for(self, harness: Harness) -> str:
        return self.claude_session if harness is Harness.CLAUDE_CODE else self.agy_session

    def switch(self, agent_id: int, old_harness: Harness, new_harness: Harness) -> None:
        read_extent = extent_reader_at(self.meiva_home, self.environ)
        stmts = harness_switch(
            agent_id,
            SwitchFacts(
                new_harness=new_harness.value,
                model=None,
                by="operator",
                message=f"switch {old_harness.value} -> {new_harness.value}",
                leaving=read_extent(agent_id, old_harness.value),
                arriving=read_extent(agent_id, new_harness.value),
            ),
        )
        with self.db_conn.transaction():
            for query, params in stmts:
                _ = self.db_conn.execute(query, params)
            _ = self.db_conn.execute(
                "UPDATE agents_meta SET status='idling', runtime_generation=NULL, runtime_owner=NULL "
                "WHERE id=%s",
                (agent_id,),
            )

    async def settle_publications(self, agent_id: int) -> None:
        clock = Clock(ClockConfig("UTC", "UTC", False), timers=SYSTEM_TIMERS)
        with self.database.pool(min_size=1, max_size=1) as sync_pool:
            _ = await reconcile_effects(
                self.aops_pool,
                agent_id,
                EffectKind.PUBLICATION,
                publication_settler(sync_pool, clock, self.event_bus),
            )

    async def run_visible_turn(
        self,
        agent: int,
        harness: Harness,
        *,
        turn_tag: str,
        reply_body: str,
    ) -> tuple[RuntimeIncarnation, list[str]]:
        session_id = self.session_for(harness)
        _ = insert(self.db_conn, agent)
        incarnation = await admit_hosted_runtime(
            self.aops_pool, agent, _MACHINE, uuid4(), db=self.database, home=self.meiva_home
        )
        assert incarnation is not None and incarnation.write_lease is not None
        assert await self.recovery.before_turn(incarnation, harness)

        input_key = _insert_claimed_chat(self.db_conn, agent, f"Prompt {turn_tag}")
        stored = self.registry.load(agent, harness=harness.value)
        generation = 1 if stored is None else stored.generation + 1
        if stored is not None:
            assert stored.session_id == session_id
        self.registry.save(
            SessionRecord(
                agent,
                session_id,
                str(self.workspace),
                "test-model",
                "",
                "",
                harness.value,
                generation,
            )
        )

        emitted: list[str] = []
        drafts = ExternalDrafts(
            self.aops_pool,
            incarnation,
            UserDeliveryMode.PREFIX,
            emitted.append,
            None,
            bus=self.event_bus,
        )
        await drafts.observe(
            TurnStarted(f"live-{turn_tag}", TurnOrigin.INPUT, (input_key,), generation),
            session_id,
        )
        visible_reply = f"MEIVA_DISPLAY_TO_USER\n{reply_body}"
        await drafts.observe(TextDelta(f"live-{turn_tag}", visible_reply, None), session_id)
        await drafts.observe(_completed(f"live-{turn_tag}", session_id, generation), session_id)

        if harness is Harness.CLAUDE_CODE:
            _append_claude_turn(
                _claude_path(self.home, self.workspace, session_id),
                input_key=input_key,
                input_text=f"Prompt {turn_tag}",
                reply_text=visible_reply,
                turn_tag=turn_tag,
            )
        else:
            _append_agy_turn(
                _agy_path(self.home, session_id),
                input_key=input_key,
                input_text=f"Prompt {turn_tag}",
                reply_text=visible_reply,
            )

        await self.recovery.recover(incarnation)
        await drafts.finish(force=True)
        assert await settle_hosted_runtime(self.aops_pool, incarnation, bus=self.event_bus)
        await self.settle_publications(agent)
        return incarnation, emitted

    async def run_failed_activation(self, agent: int, harness: Harness) -> None:
        _ = insert(self.db_conn, agent)
        incarnation = await admit_hosted_runtime(
            self.aops_pool, agent, _MACHINE, uuid4(), db=self.database, home=self.meiva_home
        )
        assert incarnation is not None
        assert await self.recovery.before_turn(incarnation, harness)
        assert await settle_hosted_runtime(self.aops_pool, incarnation, bus=self.event_bus)

    def assert_epoch_sealed(
        self,
        agent: int,
        *,
        expected_epoch: int,
        expected_pub_count: int,
    ) -> None:
        stream = self.db_conn.execute(
            "SELECT epoch, last_seq FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
        ).fetchone()
        assert stream is not None and stream[0] == expected_epoch
        replies = self.db_conn.execute(
            "SELECT count(*) FROM agent_runtime_events "
            "WHERE agent_id=%s AND epoch=%s AND kind='reply' AND provenance='provider'",
            (agent, expected_epoch),
        ).fetchone()
        assert replies is not None and replies[0] >= 1
        pubs = self.db_conn.execute(
            "SELECT count(*) FROM agent_publications WHERE agent_id=%s", (agent,)
        ).fetchone()
        assert pubs == (expected_pub_count,)
        self.db_conn.commit()


async def test_harness_switch_a_to_b_and_a_to_b_to_a_seals_events_and_publications(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = _SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = _create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    inc0, emitted0 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0", reply_body="Agy epoch 0"
    )
    assert emitted0 and inc0.write_lease is not None and inc0.write_lease.epoch == 0
    env.assert_epoch_sealed(agent, expected_epoch=0, expected_pub_count=1)

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    inc1, emitted1 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e1", reply_body="Claude epoch 1"
    )
    assert emitted1 and inc1.write_lease is not None and inc1.write_lease.epoch == 1
    env.assert_epoch_sealed(agent, expected_epoch=1, expected_pub_count=2)

    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    inc2, emitted2 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e2", reply_body="Agy epoch 2 resumed"
    )
    assert emitted2 and inc2.write_lease is not None and inc2.write_lease.epoch == 2
    env.assert_epoch_sealed(agent, expected_epoch=2, expected_pub_count=3)


@pytest.mark.parametrize("preseed_historical_b", [True, False], ids=["existing-session", "fresh-b"])
async def test_harness_switch_after_failed_activation_seals_events_and_publications(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    preseed_historical_b: bool,
) -> None:
    env = _SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = _create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    if preseed_historical_b:
        pre_key = _insert_claimed_chat(db_conn, agent, "Old pre-switch prompt")
        _append_claude_turn(
            _claude_path(env.home, env.workspace, env.claude_session),
            input_key=pre_key,
            input_text="Old pre-switch prompt",
            reply_text="MEIVA_DISPLAY_TO_USER\nHistorical pre-switch reply",
            turn_tag="legacy-pre",
        )
        env.registry.save(
            SessionRecord(
                agent,
                env.claude_session,
                str(env.workspace),
                "claude-opus",
                "",
                "",
                "claude_code",
                5,
            )
        )

    _, emitted0 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0", reply_body="Agy epoch 0"
    )
    assert emitted0
    env.assert_epoch_sealed(agent, expected_epoch=0, expected_pub_count=1)

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    await env.run_failed_activation(agent, Harness.CLAUDE_CODE)

    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    inc2, emitted2 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e2", reply_body="Agy epoch 2 after failed B"
    )
    assert emitted2 and inc2.write_lease is not None and inc2.write_lease.epoch == 2
    env.assert_epoch_sealed(agent, expected_epoch=2, expected_pub_count=2)

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    inc3, emitted3 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e3", reply_body="Claude epoch 3"
    )
    assert emitted3 and inc3.write_lease is not None and inc3.write_lease.epoch == 3
    env.assert_epoch_sealed(agent, expected_epoch=3, expected_pub_count=3)


async def test_same_session_file_return_with_gap_seals_events_and_publications(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = _SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = _create_stream_agent(db_conn, harness=Harness.CLAUDE_CODE)

    _, emitted0 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e0", reply_body="Claude epoch 0"
    )
    assert emitted0
    env.assert_epoch_sealed(agent, expected_epoch=0, expected_pub_count=1)

    env.switch(agent, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY)
    _, emitted1 = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e1", reply_body="Agy epoch 1"
    )
    assert emitted1
    env.assert_epoch_sealed(agent, expected_epoch=1, expected_pub_count=2)

    claude_file = _claude_path(env.home, env.workspace, env.claude_session)
    with claude_file.open("ab") as handle:
        _ = handle.write((dumps({"type": "last-prompt"}) + "\n").encode("utf-8"))

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)
    inc2, emitted2 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e2", reply_body="Claude epoch 2 after gap"
    )
    assert emitted2 and inc2.write_lease is not None and inc2.write_lease.epoch == 2
    env.assert_epoch_sealed(agent, expected_epoch=2, expected_pub_count=3)


def _assert_epoch0_switch_turn_closed(db_conn: psycopg.Connection, agent: int) -> None:
    epoch0_events: list[tuple[int, str, UUID | None]] = [
        (int(row[0]), str(row[1]), row[2])
        for row in db_conn.execute(
            "SELECT seq, kind, turn_id FROM agent_runtime_events "
            "WHERE agent_id=%s AND epoch=0 ORDER BY seq",
            (agent,),
        ).fetchall()
    ]
    opened_turns = [turn for _seq, kind, turn in epoch0_events if kind == "turn_opened"]
    ended_turns = [turn for _seq, kind, turn in epoch0_events if kind == "turn_ended"]
    assert len(opened_turns) == 2
    assert set(opened_turns) == set(ended_turns)
    switch_turn = opened_turns[-1]
    switch_seq_by_kind = {kind: seq for seq, kind, turn in epoch0_events if turn == switch_turn}
    assert (
        switch_seq_by_kind["turn_opened"]
        < switch_seq_by_kind["reply"]
        < switch_seq_by_kind["turn_ended"]
    )
    assert db_conn.execute(
        "SELECT count(*) FROM agent_publications WHERE agent_id=%s", (agent,)
    ).fetchone() == (2,)
    db_conn.commit()


async def test_in_flight_turn_at_harness_switch_closes_with_tail_and_turn_ended(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = _SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = _create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)

    _, _ = await env.run_visible_turn(
        agent, Harness.ANTIGRAVITY, turn_tag="e0-t1", reply_body="First reply"
    )
    env.assert_epoch_sealed(agent, expected_epoch=0, expected_pub_count=1)

    _ = insert(db_conn, agent)
    inc0 = await admit_hosted_runtime(
        aops_pool, agent, _MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc0 is not None
    assert await env.recovery.before_turn(inc0, Harness.ANTIGRAVITY)
    input_key = _insert_claimed_chat(db_conn, agent, "Switch yourself to Claude")
    drafts = ExternalDrafts(
        aops_pool, inc0, UserDeliveryMode.PREFIX, lambda _payload: None, None, bus=event_bus
    )
    await drafts.observe(
        TurnStarted("live-switch", TurnOrigin.INPUT, (input_key,), 1), env.agy_session
    )
    _append_agy_turn(
        _agy_path(env.home, env.agy_session),
        input_key=input_key,
        input_text="Switch yourself to Claude",
        reply_text="MEIVA_DISPLAY_TO_USER\nSwitching now",
    )

    env.switch(agent, Harness.ANTIGRAVITY, Harness.CLAUDE_CODE)

    warnings: list[str] = []
    sink_id = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        await drafts.finish(force=True)
    finally:
        logger.remove(sink_id)
    assert any("External timeline turn end deferred" in msg for msg in warnings)

    _ = db_conn.execute(
        "UPDATE runtime_record_bindings SET next_check_at='-infinity' WHERE agent_id=%s", (agent,)
    )
    db_conn.commit()
    await env.recovery.recover_once()
    await env.settle_publications(agent)
    _assert_epoch0_switch_turn_closed(db_conn, agent)

    inc1, emitted1 = await env.run_visible_turn(
        agent, Harness.CLAUDE_CODE, turn_tag="e1-after-switch", reply_body="Now running on Claude"
    )
    assert emitted1 and inc1.write_lease is not None and inc1.write_lease.epoch == 1
    env.assert_epoch_sealed(agent, expected_epoch=1, expected_pub_count=3)


async def test_failed_turn_end_without_switch_warns_and_recovers_on_idle_tick(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    env = _SwitchEnv.build(db_conn, aops_pool, database, event_bus, tmp_path)
    agent = _create_stream_agent(db_conn, harness=Harness.ANTIGRAVITY)
    _ = insert(db_conn, agent)
    inc = await admit_hosted_runtime(
        aops_pool, agent, _MACHINE, uuid4(), db=database, home=env.meiva_home
    )
    assert inc is not None
    assert await env.recovery.before_turn(inc, Harness.ANTIGRAVITY)
    input_key = _insert_claimed_chat(db_conn, agent, "Hello")
    env.registry.save(
        SessionRecord(
            agent, env.agy_session, str(env.workspace), "gemini", "", "", "antigravity", 1
        )
    )
    drafts = ExternalDrafts(
        aops_pool, inc, UserDeliveryMode.PREFIX, lambda _payload: None, None, bus=event_bus
    )
    await drafts.observe(TurnStarted("live-1", TurnOrigin.INPUT, (input_key,), 1), env.agy_session)
    _append_agy_turn(
        _agy_path(env.home, env.agy_session),
        input_key=input_key,
        input_text="Hello",
        reply_text="MEIVA_DISPLAY_TO_USER\nHi there",
    )
    await env.recovery.recover(inc)

    assert await settle_hosted_runtime(aops_pool, inc, bus=event_bus)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET runtime_generation=NULL, runtime_owner=NULL WHERE id=%s",
            (agent,),
        )

    warnings: list[str] = []
    sink_id = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        await drafts.finish(force=True)
    finally:
        logger.remove(sink_id)
    assert any("External timeline turn end deferred" in msg for msg in warnings)

    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='turn_ended'",
        (agent,),
    ).fetchone() == (0,)
    db_conn.commit()

    await env.recovery.recover_once()
    events = db_conn.execute(
        "SELECT kind, turn_id FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq", (agent,)
    ).fetchall()
    opened = [row[1] for row in events if row[0] == "turn_opened"]
    ended = [row[1] for row in events if row[0] == "turn_ended"]
    assert len(opened) == 1
    assert ended == opened
