from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from json import dumps
from pathlib import Path
from random import SystemRandom
from typing import Literal, cast
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.epochs.extent import extent_reader_at
from base.agents.epochs.session_facts import record_session_creation
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.history.runtime_locators import (
    RecordBodyBatch,
    RecordBodyLocator,
)
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.incarnation.restart_transition import RestartTransition
from base.agents.messages.harness_input_key import row_input_key
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import EffectKind, wire_key
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig, Timers
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.tests.identity_rows import create_agent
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
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.paths import harness_sessions_dir
from ops.rpc_schemas import HarnessTimelineReadRequest
from services.agent_runner.agent_host.lifecycle.restart import apply_lifecycle_command
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    log_prior_seal_summary,
    seal_open_prior_bindings,
)
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts
from services.agent_runner.agent_host.timeline.runtime_timeline_effects import (
    publication_settler,
    reconcile_effects,
)
from services.agent_runner.tests.record_body_reader import (
    read_harness_body_batch,
)

MACHINE = "switch-timeline-test"
STAMP = datetime(2026, 12, 4, 5, 0, tzinfo=UTC).isoformat()


def claude_path(home: Path, workspace: Path, session_id: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    return home / ".claude" / "projects" / slug / f"{session_id}.jsonl"


def agy_path(home: Path, session_id: str) -> Path:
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


def append_claude_turn(
    path: Path,
    *,
    input_key: str,
    input_text: str,
    reply_text: str,
    turn_tag: str,
    stamp: str = STAMP,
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
                "timestamp": stamp,
                "promptId": f"prompt-{turn_tag}",
                "message": {"role": "user", "content": input_text},
            },
            {
                "type": "assistant",
                "uuid": f"asst-{turn_tag}",
                "timestamp": stamp,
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


def append_agy_turn(
    path: Path,
    *,
    input_key: str,
    input_text: str,
    reply_text: str,
    stamp: str = STAMP,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        header = (
            dumps({"type": "PLANNER_RESPONSE", "status": "GENERATING", "created_at": stamp}) + "\n"
        )
        _ = path.write_bytes(header.encode("utf-8"))
    offset = path.stat().st_size
    user_row = (
        dumps(
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": stamp,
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
                "created_at": stamp,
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


def insert_claimed_chat(db_conn: psycopg.Connection, agent_id: int, content: str) -> str:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'chat', 'user', 'claimed', %s, %s) RETURNING id",
            (agent_id, content, STAMP, STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row_input_key(row[0], None)


def completed_event(turn_id: str, session_id: str, generation: int) -> TurnCompleted:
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


def create_stream_agent(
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
            (agent, MACHINE, harness.value, mode.value),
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


def _body_request_for_binding(
    agent: int,
    binding: reader.RecordBinding,
    group: list[reader.EventRow],
    mode: UserDeliveryMode,
) -> HarnessTimelineReadRequest:
    locators = tuple(
        RecordBodyLocator(
            seq=str(event.seq),
            source_key=wire_key(event.source_key),
            start=event.start_pos or 0,
            end=event.end_pos or 0,
            block=event.block_pos or 0,
            anchor=event.anchor_digest.hex() if event.anchor_digest else "",
        )
        for event in group
    )
    harness = cast(Literal["claude_code", "codex", "antigravity"], binding.harness)
    batch = RecordBodyBatch(
        wire_version=1,
        agent_id=binding.agent_id,
        epoch=binding.epoch,
        harness=harness,
        session_id=binding.session_id,
        binding_id=binding.binding_id,
        binding_revision=binding.binding_revision,
        placement_revision=binding.placement_revision,
        record_revision=binding.record_revision,
        floor=binding.floor,
        sealed_end=binding.sealed_end,
        seal_anchor=binding.seal_anchor,
        locators=locators,
    )
    return HarnessTimelineReadRequest(
        agent_id=agent,
        harness=harness,
        limit=len(locators),
        explicit_visibility=mode is UserDeliveryMode.PREFIX,
        delivery_mode=mode,
        body_batch=batch,
    )


@dataclass(frozen=True, slots=True)
class SwitchEnv:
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
        *,
        timers: Timers | None = None,
    ) -> SwitchEnv:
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
            machine=MACHINE,
            rng=SecureRandom(SystemRandom()),
            runtime_owner=uuid4(),
            delivery_mode=UserDeliveryMode.PREFIX,
            timers=timers,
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

    def switch(
        self,
        agent_id: int,
        old_harness: Harness,
        new_harness: Harness,
        *,
        use_extent_reader: bool = True,
    ) -> None:
        read_extent = extent_reader_at(self.meiva_home, self.environ)
        stmts = harness_switch(
            agent_id,
            SwitchFacts(
                new_harness=new_harness.value,
                model=None,
                by="operator",
                message=f"switch {old_harness.value} -> {new_harness.value}",
                leaving=read_extent(agent_id, old_harness.value) if use_extent_reader else None,
                arriving=read_extent(agent_id, new_harness.value) if use_extent_reader else None,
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

        self.align_legacy_stream(agent_id)

    def align_legacy_stream(self, agent: int) -> None:
        with self.db_conn.transaction():
            _ = self.db_conn.execute(
                "UPDATE agent_runtime_streams s SET epoch=e.seq,context_id=gen_random_uuid() "
                "FROM agent_harness_epochs e WHERE s.agent_id=%s AND e.agent_id=s.agent_id "
                "AND e.ended_at IS NULL AND s.epoch <> e.seq",
                (agent,),
            )

    async def apply_switch(self, agent: int, target: Harness) -> None:
        _ = insert(self.db_conn, agent)
        owner = await admit_hosted_runtime(
            self.aops_pool, agent, MACHINE, uuid4(), db=self.database, home=self.meiva_home
        )
        assert owner is not None
        with self.db_conn.transaction():
            _ = self.db_conn.execute(
                "INSERT INTO inbound_messages(agent_id,content,kind,source,payload) "
                "VALUES(%s,'test switch','restart','user',%s)",
                (agent, Jsonb(RestartTransition(target.value, {}).payload())),
            )
        _ = await claim_inbound_batch(
            self.aops_pool, agent, incarnation=owner, deliverable_by_harness=True
        )

        async def stopped(aid: int) -> None:
            assert aid == agent

        assert (
            await apply_lifecycle_command(
                self.aops_pool,
                owner,
                bus=self.event_bus,
                resume_turn=False,
                prepare=partial(
                    self.recovery.switch_writer.prepare, owner, stopped, 10.0, system_clock().now
                ),
            )
            == "restart"
        )

    async def close_legacy_prior(self, agent: int, epoch: int) -> None:
        self.align_legacy_stream(agent)
        async with self.aops_pool.connection() as conn, conn.transaction():
            _ = await conn.execute("SET TRANSACTION READ WRITE")
            summary = await seal_open_prior_bindings(conn, agent, MACHINE, epoch)
        log_prior_seal_summary(agent, epoch, summary)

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
        check_open_stream_epoch: bool = True,
    ) -> tuple[RuntimeIncarnation, list[str]]:
        session_id = self.session_for(harness)
        _ = insert(self.db_conn, agent)
        incarnation = await admit_hosted_runtime(
            self.aops_pool, agent, MACHINE, uuid4(), db=self.database, home=self.meiva_home
        )
        assert incarnation is not None and incarnation.write_lease is not None
        assert await self.recovery.before_turn(incarnation, harness)

        input_key = insert_claimed_chat(self.db_conn, agent, f"Prompt {turn_tag}")
        stored = self.registry.load(agent, harness=harness.value)
        generation = 1 if stored is None else stored.generation + 1
        if stored is None:
            await record_session_creation(self.aops_pool, incarnation, session_id)
        else:
            assert stored.session_id == session_id
        now_iso = Clock(ClockConfig("UTC", "UTC", False), timers=SYSTEM_TIMERS).now().isoformat()
        created_at = now_iso if stored is None or not stored.created_at else stored.created_at
        self.registry.save(
            SessionRecord(
                agent,
                session_id,
                str(self.workspace),
                "test-model",
                created_at,
                now_iso,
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
            clock=system_clock(),
        )
        await drafts.observe(
            TurnStarted(f"live-{turn_tag}", TurnOrigin.INPUT, (input_key,), generation),
            session_id,
        )
        if check_open_stream_epoch:
            stream_before = self.db_conn.execute(
                "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s", (agent,)
            ).fetchone()
            assert stream_before == (incarnation.write_lease.epoch,)
            self.db_conn.commit()
        visible_reply = f"MEIVA_DISPLAY_TO_USER\n{reply_body}"
        await drafts.observe(TextDelta(f"live-{turn_tag}", visible_reply, None), session_id)
        await drafts.observe(
            completed_event(f"live-{turn_tag}", session_id, generation), session_id
        )

        if harness is Harness.CLAUDE_CODE:
            append_claude_turn(
                claude_path(self.home, self.workspace, session_id),
                input_key=input_key,
                input_text=f"Prompt {turn_tag}",
                reply_text=visible_reply,
                turn_tag=turn_tag,
            )
        else:
            append_agy_turn(
                agy_path(self.home, session_id),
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
            self.aops_pool, agent, MACHINE, uuid4(), db=self.database, home=self.meiva_home
        )
        assert incarnation is not None
        assert await self.recovery.before_turn(incarnation, harness)
        assert await settle_hosted_runtime(self.aops_pool, incarnation, bus=self.event_bus)

    def read_publications_via_prod_reader(
        self, agent: int, mode: UserDeliveryMode = UserDeliveryMode.PREFIX
    ) -> list[tuple[int, str]]:
        raw_keys = self.db_conn.execute(
            "SELECT runtime_source_key FROM agent_publications WHERE agent_id=%s ORDER BY id",
            (agent,),
        ).fetchall()
        keys = [row[0] for row in raw_keys if isinstance(row[0], bytes)]
        self.db_conn.commit()
        if not keys:
            return []
        with self.database.pool(min_size=1, max_size=1) as sync_pool:
            with sync_pool.connection() as conn:
                events_by_key = reader.publication_events(conn, agent, keys)
                bindings = reader.record_bindings(conn, list(events_by_key.values()))
            ordered_events = [events_by_key[key] for key in keys]
            by_binding: dict[UUID, list[reader.EventRow]] = defaultdict(list)
            for event in ordered_events:
                assert event.binding_id is not None
                by_binding[event.binding_id].append(event)
            payload_by_seq: dict[int, str] = {}
            for binding_id, group in by_binding.items():
                req = _body_request_for_binding(agent, bindings[binding_id], group, mode)
                result = read_harness_body_batch(
                    req,
                    pool=sync_pool,
                    home=self.meiva_home,
                    environ=self.environ,
                    machine=MACHINE,
                    unread=UnreadRows(),
                )
                for body in result.bodies:
                    assert body.body_state is RuntimeBodyState.AVAILABLE
                    assert body.item is not None and body.item.user_facing
                    payload_by_seq[int(body.seq)] = body.item.payload.strip()
        return [(event.epoch, payload_by_seq[event.seq]) for event in ordered_events]

    def assert_epoch_sealed(
        self,
        agent: int,
        *,
        expected_epoch: int,
        expected_replies_in_epoch: int,
        expected_pubs: tuple[tuple[int, str], ...],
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
        assert replies == (expected_replies_in_epoch,)
        effects = self.db_conn.execute(
            "SELECT state FROM agent_runtime_effects "
            "WHERE agent_id=%s AND kind='publication' ORDER BY effect_no",
            (agent,),
        ).fetchall()
        assert [row[0] for row in effects] == ["acked"] * len(expected_pubs)
        self.db_conn.commit()
        hydrated = self.read_publications_via_prod_reader(agent)
        assert hydrated == list(expected_pubs)
