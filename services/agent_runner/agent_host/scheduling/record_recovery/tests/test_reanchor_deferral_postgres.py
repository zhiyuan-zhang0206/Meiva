import asyncio
import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from base.agents.history.runtime_locators import TimelinePending
from base.agents.history.transcript_timeline import record_identity
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.history.transcript_timeline.record.quote import RecordQuoteQuery, read_record_quote
from base.agents.history.transcript_timeline.sent import quoted_inbound_matches
from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.clock.tests.manual_timers import ManualTimers
from base.db.scan import KeysetScan
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    BoundInput,
    input_ledger_signature,
    input_row_digest,
    inputs_path,
    load_ledger,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.session.transcript.record_file import RecordFile, UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.effects import (
    RefreshKey,
    announce_refreshes,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
    TimelineSeal,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    RecordStore,
)
from services.agent_runner.agent_host.scheduling.record_recovery.tests.seal_support import (
    ProduceTimeline,
    prepare_without_read,
)


async def test_ambiguous_digest_preserves_cut_and_emits_audit_and_stalled_alert(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    agent = create_agent(db_conn)
    owner = RuntimeIncarnation(agent, uuid4(), uuid4())
    machine, session = "ambiguous-record-test", "codex-session"
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,'codex',%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET status=EXCLUDED.status,machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, machine, owner.generation, owner.owner),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,'codex',%s,'birth')",
        (agent, session),
    )
    db_conn.commit()

    path = tmp_path / "rollout.jsonl"
    first = b'{"ordinal":1}\n'
    repeated = b'{"type":"event_msg","payload":{"type":"item_completed"}}\n'
    original = first + repeated + repeated
    _ = path.write_bytes(original)
    timers = ManualTimers()
    store = RecordStore(aops_pool)
    scanner = RecordRecovery(
        store, budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0, timers=timers
    )
    binding = BindingSpec(uuid4(), agent, 0, session, "codex", machine, 0, 1)
    source = SourceRegistration(RECORD, session, path, "rollout", ZERO_CUT, ZERO_CUT, ZERO_CUT)
    assert await store.register(owner, binding, sources=(source,), writer_closed=True)

    projected: list[object] = []

    async def reduce(
        _conn: psycopg.AsyncConnection, _prepared: PreparedSource, rows: tuple[SourceCandidate, ...]
    ) -> tuple[str, ...]:
        projected.extend(row.data for row in rows)
        return ()

    recovery = OwnerRecordRecovery(scanner, reduce, uuid4)
    await recovery.recover(owner, machine)
    _ = path.write_bytes(first + b"\x00\n" + repeated + repeated + b'{"ordinal":2}\n')
    await recovery.recover(owner, machine)
    assert loguru_records.extras(event="record_recovery_stalled") == []
    timers.advance(300)
    await recovery.recover(owner, machine)
    [alert] = loguru_records.extras(event="record_recovery_stalled")
    assert alert["binding_id"] == str(binding.binding_id)
    assert "ambiguous" in str(alert["reason"])
    assert len(projected) == 3
    assert db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (len(original),)
    assert db_conn.execute(
        "SELECT event_name,attributes->>'binding_id' FROM audit_events "
        "WHERE agent_id=%s AND event_name LIKE 'record_recovery_%%'",
        (agent,),
    ).fetchall() == [("record_recovery_ambiguous_digest", str(binding.binding_id))]


@pytest.mark.parametrize("between", [33, 34, 65])
async def test_pending_revision_ahead_of_the_cut_does_not_stop_recovery(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, between: int
) -> None:
    agent = create_agent(db_conn)
    owner = RuntimeIncarnation(agent, uuid4(), uuid4())
    machine, session = "pending-revision-test", "antigravity-session"
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,'antigravity',%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET status=EXCLUDED.status,machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, machine, owner.generation, owner.owner),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,'antigravity',%s,'birth')",
        (agent, session),
    )
    db_conn.commit()
    path = tmp_path / "transcript_full.jsonl"

    def line(step: int, text: str) -> bytes:
        return (
            json.dumps({"step_index": step, "type": "GENERIC", "content": text}) + "\n"
        ).encode()

    before = line(0, "prelude")
    current = line(1, "current pending")
    later = line(1, "revised pending")
    _ = path.write_bytes(before + current)
    delivered: list[object] = []
    revisions: list[object] = []
    accept = False

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, prepared: PreparedSource
    ) -> TimelineSeal:
        delivered.extend(row.data["step_index"] for row in prepared.batch.candidates)
        if accept:
            revisions.extend(row.data["content"] for _, row in prepared.timeline_pending)
            return TimelineSeal(pending=())
        return TimelineSeal()

    store = RecordStore(aops_pool, produce_timeline=prepare_without_read(project))
    scanner = RecordRecovery(store, budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0)
    binding = BindingSpec(uuid4(), agent, 0, session, "antigravity", machine, 0, 1)
    assert await store.register(
        owner,
        binding,
        sources=(SourceRegistration(RECORD, session, path, "agy", ZERO_CUT, ZERO_CUT, ZERO_CUT),),
        writer_closed=True,
    )

    async def reduce(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        _rows: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        return ()

    worker = OwnerRecordRecovery(scanner, reduce, uuid4)
    await worker.recover(owner, machine)
    ref = TimelinePending(len(before), len(before + current), sha256(current).hexdigest(), uuid4())
    _ = db_conn.execute(
        "UPDATE runtime_source_watermarks SET pending_refs=%s WHERE binding_id=%s",
        ([ref.ref()], binding.binding_id),
    )
    db_conn.commit()
    fresh = b"".join(line(step, "fresh") for step in range(2, between + 2))
    _ = path.write_bytes(line(0, "longer prelude") + current + fresh + later)
    accept = True
    await worker.recover(owner, machine)
    await worker.recover(owner, machine)
    assert delivered == list(range(between + 2))
    assert revisions == ["revised pending"]
    assert db_conn.execute(
        "SELECT complete_position,pending_refs FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (path.stat().st_size, [])


async def _repair_worker(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    path: Path,
    harness: str,
    project: ProduceTimeline,
) -> tuple[RuntimeIncarnation, BindingSpec, OwnerRecordRecovery]:
    agent = create_agent(db_conn)
    owner = RuntimeIncarnation(agent, uuid4(), uuid4())
    machine, session = "coordinate-repair-test", "coordinate-session"
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET status=EXCLUDED.status,machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, machine, harness, owner.generation, owner.owner),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,%s,%s,'birth')",
        (agent, harness, session),
    )
    db_conn.commit()
    store = RecordStore(pool, produce_timeline=prepare_without_read(project))
    binding = BindingSpec(uuid4(), agent, 0, session, harness, machine, 0, 1)
    cut = SourceRegistration(RECORD, session, path, "jsonl", ZERO_CUT, ZERO_CUT, ZERO_CUT)
    assert await store.register(owner, binding, sources=(cut,), writer_closed=True)
    scanner = RecordRecovery(store, budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0)
    return owner, binding, OwnerRecordRecovery(scanner, _no_effect, uuid4)


async def test_refresh_scan_advances_past_a_page_of_failed_acknowledgements(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, _source: PreparedSource
    ) -> TimelineSeal:
        return TimelineSeal()

    path = tmp_path / "rollout.jsonl"
    path.touch()
    _, binding, _ = await _repair_worker(db_conn, aops_pool, path, "codex", project)
    _ = db_conn.execute(
        "INSERT INTO runtime_record_refresh_intents (binding_id,source_kind,source_key,created_at) "
        "SELECT %s,'record',key,now()-interval '10 minutes' FROM unnest(%s::text[]) AS key",
        (binding.binding_id, ["a-poison", "b-poison", "c-healthy"]),
    )
    _ = db_conn.execute("""
        CREATE FUNCTION reject_one_refresh_ack() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE check_violation USING MESSAGE = 'refresh intent cannot be acknowledged';
        END; $$;
        CREATE TRIGGER reject_one_refresh_ack BEFORE DELETE ON runtime_record_refresh_intents
        FOR EACH ROW WHEN (OLD.source_key IN ('a-poison','b-poison'))
        EXECUTE FUNCTION reject_one_refresh_ack();
        """)
    db_conn.commit()
    scan = KeysetScan[RefreshKey]()
    try:
        await announce_refreshes(aops_pool, event_bus, binding.machine, 2, scan)
        assert scan.skipped == 2
        assert scan.oldest_pending_age_seconds >= 600
        assert scan.after == (binding.binding_id, RECORD, "b-poison")
        await announce_refreshes(aops_pool, event_bus, binding.machine, 2, scan)
        assert scan.after is None
        assert db_conn.execute(
            "SELECT source_key FROM runtime_record_refresh_intents WHERE binding_id=%s ORDER BY 1",
            (binding.binding_id,),
        ).fetchall() == [("a-poison",), ("b-poison",)]
    finally:
        db_conn.rollback()
        _ = db_conn.execute("DROP TRIGGER reject_one_refresh_ack ON runtime_record_refresh_intents")
        _ = db_conn.execute("DROP FUNCTION reject_one_refresh_ack()")
        db_conn.commit()


async def test_refresh_ack_keeps_a_same_key_intent_replaced_during_publish(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, _source: PreparedSource
    ) -> TimelineSeal:
        return TimelineSeal()

    class PausedPublisher:
        def __init__(self) -> None:
            self.started, self.release = asyncio.Event(), asyncio.Event()
            self.published = 0

        async def publish_best_effort(self, payload: str, *, context: str) -> int:
            assert json.loads(payload)["role"] == "agent_updated"
            assert context == "record_recovery"
            self.published += 1
            self.started.set()
            await self.release.wait()
            return 1

    path = tmp_path / "rollout.jsonl"
    path.touch()
    _, binding, _ = await _repair_worker(db_conn, aops_pool, path, "codex", project)
    scan = KeysetScan[RefreshKey]()
    publisher = PausedPublisher()
    async with aops_pool.connection() as writer:
        params = (binding.binding_id, RECORD, "same-key")
        insert = """
            INSERT INTO runtime_record_refresh_intents (binding_id,source_kind,source_key)
            VALUES (%s,%s,%s) RETURNING xmin::text
        """
        old = await (await writer.execute(insert, params)).fetchone()
        await writer.commit()
        reader = asyncio.create_task(
            announce_refreshes(aops_pool, publisher, binding.machine, 2, scan)
        )
        try:
            await asyncio.wait_for(publisher.started.wait(), timeout=5)
            async with writer.transaction():
                _ = await writer.execute(
                    "DELETE FROM runtime_record_refresh_intents "
                    "WHERE (binding_id,source_kind,source_key) = (%s,%s,%s)",
                    params,
                )
                new = await (await writer.execute(insert, params)).fetchone()
                assert old is not None and new is not None and new != old
            publisher.release.set()
            await reader
        finally:
            if not reader.done():
                _ = reader.cancel()
                _ = await asyncio.gather(reader, return_exceptions=True)
        select = """
            SELECT xmin::text FROM runtime_record_refresh_intents
            WHERE (binding_id,source_kind,source_key) = (%s,%s,%s)
        """
        assert await (await writer.execute(select, params)).fetchone() == new
        await announce_refreshes(aops_pool, publisher, binding.machine, 2, scan)
        assert await (await writer.execute(select, params)).fetchone() is None
        assert publisher.published == 2


async def _no_effect(
    _conn: psycopg.AsyncConnection, _prepared: PreparedSource, _rows: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


def _line(row: dict[str, object]) -> bytes:
    return (json.dumps(row) + "\n").encode()


@pytest.mark.parametrize("reanchors", [2, 3])
async def test_moving_a_unique_digest_retires_its_previous_byte_witness(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, reanchors: int
) -> None:
    path = tmp_path / "rollout.jsonl"
    stable = _line({"type": "event_msg", "payload": {"type": "item_completed", "persisted": "one"}})
    _ = path.write_bytes(stable)
    delivered: list[int] = []
    repairs: list[int] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        for row in source.batch.candidates:
            if isinstance(reply := row.data.get("ordinal"), int):
                delivered.append(reply)
        if source.batch.repair is not None:
            repairs.append(source.batch.cut.position)
        return TimelineSeal()

    owner, binding, worker = await _repair_worker(db_conn, aops_pool, path, "codex", project)
    await worker.recover(owner, binding.machine)
    assert await worker.scanner.wake_ids(binding.machine) == []

    path.unlink()
    path.mkdir()
    assert await worker.scanner.wake_ids(binding.machine) == [binding.agent_id]
    path.rmdir()
    path.symlink_to(path.name)
    assert await worker.scanner.wake_ids(binding.machine) == [binding.agent_id]
    path.unlink()

    suffix = b""
    for step in range(1, reanchors + 1):
        suffix += _line({"ordinal": step})
        prefix = b"\x00" * step + b"\n"
        raw = prefix + stable + suffix
        _ = path.write_bytes(raw)
        await worker.recover(owner, binding.machine)
        active = db_conn.execute(
            "SELECT DISTINCT source_offset FROM runtime_source_facts "
            "WHERE binding_id=%s AND content_digest=%s AND NOT retired_record_witness",
            (binding.binding_id, sha256(stable).hexdigest()),
        ).fetchall()
        assert active == [(len(prefix),)]
        db_conn.commit()
        assert repairs[-1] == len(raw)
    assert len(repairs) == reanchors
    assert delivered == list(range(1, reanchors + 1))


@pytest.mark.parametrize("case", ["shift", "different-input", "equal-text"])
async def test_reanchor_verifies_antigravity_sidecar_keys_at_the_new_row(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, case: str
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    before: dict[str, object] = {"step_index": 0, "type": "GENERIC", "content": "original"}
    opening: dict[str, object] = {
        "type": "USER_INPUT",
        "created_at": "2026-12-10T17:55:02Z",
        "content": "<USER_REQUEST>\nfirst prompt\n</USER_REQUEST>",
    }
    stable = _line({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "first reply"})
    old_offset = len(_line(before))
    _ = path.write_bytes(_line(before) + _line(opening) + stable)
    sidecar = inputs_path(path)
    record_sent_input(
        sidecar,
        key="first",
        min_offset=old_offset,
        text_sha256=text_sha256("first prompt"),
        image_count=0,
    )
    proof = input_row_digest(opening) if case == "equal-text" else None
    record_bound_inputs(sidecar, {old_offset: BoundInput("first", old_offset, proof)})
    original_ledger = sidecar.read_bytes()
    observed: list[tuple[tuple[int, str], ...]] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        if source.batch.repair is not None:
            observed.append(source.timeline_input_keys)
        return TimelineSeal()

    owner, binding, worker = await _repair_worker(db_conn, aops_pool, path, "antigravity", project)
    await worker.recover(owner, binding.machine)
    if case == "shift":
        prefix = _line({**before, "content": "original" + "x" * 42})
    else:
        replacement = {**opening, "created_at": "2026-12-10T17:55:03Z"}
        if case == "different-input":
            replacement["content"] = "<USER_REQUEST>\nanother prompt\n</USER_REQUEST>"
        prefix = _line({**before, "content": "changed!"}) + _line(replacement)
    fresh = _line({"step_index": 3, "type": "PLANNER_RESPONSE", "content": "new reply"})
    _ = path.write_bytes(prefix + _line(opening) + stable + fresh)
    await worker.recover(owner, binding.machine)
    assert observed == [((len(prefix), "first"),)]
    assert sidecar.read_bytes() == original_ledger
    reader = AntigravityRecordFile(path)
    assert [
        (row.offset, row.row[ROW_KEY]) for row in reader.rows_after(0).rows if ROW_KEY in row.row
    ] == [(len(prefix), "first")]
    with reader.quote_row(len(prefix), inbound=True) as actual:
        assert actual is not None and actual.row.row[ROW_KEY] == "first"
    with reader.quote_row(old_offset, inbound=True) as collision:
        assert collision is None or ROW_KEY not in collision.row.row


@pytest.mark.parametrize("growth", [0, 42], ids=["same-offset", "shifted"])
async def test_legacy_input_revocation_survives_the_recovery_seal(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    loguru_records: LogRecords,
    growth: int,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    prelude: dict[str, object] = {"step_index": 1, "type": "GENERIC", "content": "original"}
    prompt: dict[str, object] = {
        "step_index": 2,
        "type": "USER_INPUT",
        "status": "DONE",
        "content": "<USER_REQUEST>\nsame prompt\n</USER_REQUEST>",
        "created_at": "2026-12-10T17:55:02Z",
    }
    stable = _line({"step_index": 3, "type": "PLANNER_RESPONSE", "content": "settled"})
    old_offset = len(_line(prelude))
    _ = path.write_bytes(_line(prelude) + _line(prompt) + stable)
    ledger = inputs_path(path)
    record_sent_input(
        ledger,
        key="legacy",
        min_offset=old_offset,
        text_sha256=text_sha256("same prompt"),
        image_count=0,
    )
    record_bound_inputs(ledger, {old_offset: "legacy"})
    original_ledger = ledger.read_bytes()
    resumed: list[tuple[tuple[int, str], ...]] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        if source.batch.repair is not None:
            assert not load_ledger(ledger).unproven
            revoked = await _conn.execute(
                "SELECT current_offset FROM runtime_record_input_bindings "
                "WHERE binding_id=%s AND key=%s AND original_offset=%s",
                (source.binding.binding_id, "legacy", old_offset),
            )
            assert await revoked.fetchone() == (None,)
            resumed.append(source.timeline_input_keys)
        return TimelineSeal()

    owner, binding, worker = await _repair_worker(db_conn, aops_pool, path, "antigravity", project)
    await worker.recover(owner, binding.machine)
    inbound = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content,payload,claimed_at) "
        "VALUES (%s,'chat','user','same prompt',%s,now()) RETURNING id",
        (owner.agent_id, Jsonb({INPUT_KEY_FIELD: "legacy"})),
    ).fetchone()
    assert inbound is not None and isinstance(inbound[0], int)
    db_conn.commit()
    cached = AntigravityRecordFile(path)
    before = cached.rows_after(0).rows
    assert before[1].row[ROW_KEY] == "legacy"

    prefix = _line({**prelude, "content": "changed!" + "x" * growth})
    replacement = _line({**prompt, "created_at": "2026-12-10T17:55:09Z"})
    fresh = _line({"step_index": 4, "type": "PLANNER_RESPONSE", "content": "new reply"})
    complete = prefix + replacement + stable + fresh
    _ = path.write_bytes(complete)
    await worker.recover(owner, binding.machine)
    assert resumed == [()]
    assert load_ledger(ledger).unproven == frozenset({("legacy", old_offset)})
    assert loguru_records.extras(event="antigravity_input_binding_unproven")
    assert ledger.read_bytes() == original_ledger
    assert db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (len(complete),)
    db_conn.commit()

    durable_signature = input_ledger_signature(ledger)
    await worker.recover(owner, binding.machine)
    assert input_ledger_signature(ledger) == durable_signature
    for reader in (cached, AntigravityRecordFile(path)):
        _assert_unlabelled_input(reader, path, len(prefix))

    offset = len(prefix)
    inbound_id = inbound[0]
    session = binding.session_id
    assert session is not None
    inbound_query = RecordQuoteQuery(
        owner.agent_id,
        "antigravity",
        session,
        record_identity(owner.agent_id, "antigravity", session, offset, inbound_id),
        inbound_id,
    )
    assert (
        read_record_quote(
            AntigravityRecordFile(path),
            inbound_query,
            inbound_matches=lambda identifier, wanted: quoted_inbound_matches(
                db_conn,
                owner.agent_id,
                identifier,
                wanted=wanted,
                wire_id=lambda key: wire_id("antigravity", key),
            ),
            unread=UnreadRows(),
        )
        is None
    )


def _assert_unlabelled_input(reader: AntigravityRecordFile, path: Path, offset: int) -> None:
    [ordinary] = [row for row in reader.rows_after(0).rows if row.offset == offset]
    assert ROW_KEY not in ordinary.row
    with reader.quote_row(offset, inbound=True) as quote:
        assert quote is not None and ROW_KEY not in quote.row.row
    raw = RecordFile(path).sealed_rows(0, path.stat().st_size)
    assert raw is not None
    [hydrated] = [row for row in reader.enrich_sealed_rows(raw).rows if row.offset == offset]
    assert ROW_KEY not in hydrated.row


def _legacy_bound_record(path: Path) -> tuple[bytes, dict[str, object], bytes]:
    head = _line({"step_index": 1, "type": "GENERIC", "content": "original"})
    sent: dict[str, object] = {
        "step_index": 2,
        "type": "USER_INPUT",
        "status": "DONE",
        "content": "<USER_REQUEST>\nkeep this input\n</USER_REQUEST>",
        "created_at": "2026-12-10T17:55:02Z",
    }
    tail = _line({"step_index": 3, "type": "PLANNER_RESPONSE", "content": "settled reply"})
    path.write_bytes(head + _line(sent) + tail)
    ledger = inputs_path(path)
    record_sent_input(
        ledger,
        key="legacy",
        min_offset=len(head),
        text_sha256=text_sha256("keep this input"),
        image_count=0,
    )
    record_bound_inputs(ledger, {len(head): "legacy"})
    return head, sent, tail


@pytest.mark.parametrize("times", [2, 3])
async def test_legacy_input_coordinates_compose_across_successive_repairs(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, times: int
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    head, sent, rest = _legacy_bound_record(path)
    ledger = inputs_path(path)
    observations: list[tuple[tuple[int, str], ...]] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        if source.batch.repair is not None:
            assert not source.unproven_inputs
            observations.append(source.timeline_input_keys)
        return TimelineSeal()

    owner, binding, worker = await _repair_worker(db_conn, aops_pool, path, "antigravity", project)
    await worker.recover(owner, binding.machine)
    for step in range(1, times + 1):
        prefix = _line(
            {"step_index": 1, "type": "GENERIC", "content": "original" + "x" * (42 * step)}
        )
        rest += _line(
            {"step_index": step + 3, "type": "PLANNER_RESPONSE", "content": f"reply {step}"}
        )
        path.write_bytes(prefix + _line(sent) + rest)
        await worker.recover(owner, binding.machine)
        [proof] = load_ledger(ledger).locations
        assert (proof.original_offset, proof.current_offset) == (len(head), len(prefix))
        assert observations[-1] == ((len(prefix), "legacy"),)
        assert _input_key_at(path, len(prefix)) == "legacy"
        [stored] = db_conn.execute(
            "SELECT current_offset,pending FROM runtime_record_input_bindings WHERE binding_id=%s",
            (binding.binding_id,),
        ).fetchall()
        assert stored == (len(prefix), False)
        db_conn.commit()
    assert len(observations) == times


@pytest.mark.parametrize(
    "restored", [False, True], ids=["same-bytes-retry", "original-row-restored"]
)
async def test_legacy_input_revocation_is_rolled_back_with_the_repair(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, restored: bool
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    head, sent, rest = _legacy_bound_record(path)
    ledger = inputs_path(path)

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, _source: PreparedSource
    ) -> TimelineSeal:
        return TimelineSeal()

    owner, binding, worker = await _repair_worker(db_conn, aops_pool, path, "antigravity", project)
    await worker.recover(owner, binding.machine)
    original = path.read_bytes()
    old_offset = len(head)
    assert _input_key_at(path, old_offset) == "legacy"
    fresh = _line({"step_index": 4, "type": "PLANNER_RESPONSE", "content": "new reply"})
    replaced = _line({**sent, "created_at": "2026-12-10T17:55:09Z"})
    path.write_bytes(head + replaced + rest + fresh)
    source = await _prepared_revocation(worker, owner, binding)

    async def abort(
        conn: psycopg.AsyncConnection, _source: PreparedSource, _rows: tuple[SourceCandidate, ...]
    ) -> tuple[str, ...]:
        staged = await conn.execute(
            "SELECT current_offset,pending FROM runtime_record_input_bindings WHERE binding_id=%s",
            (binding.binding_id,),
        )
        assert await staged.fetchone() == (None, True)
        assert not load_ledger(ledger).unproven
        raise RuntimeError("before cursor commit")

    with pytest.raises(RuntimeError, match="before cursor commit"):
        await worker.scanner.store.seal(owner, source, uuid4(), reduce=abort)
    assert not load_ledger(ledger).unproven
    assert db_conn.execute(
        "SELECT current_offset,pending FROM runtime_record_input_bindings WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (old_offset, False)
    assert db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (len(original),)
    db_conn.commit()
    if restored:
        path.write_bytes(original + fresh)
    await worker.recover(owner, binding.machine)
    assert _input_key_at(path, old_offset) == ("legacy" if restored else None)
    assert bool(load_ledger(ledger).unproven) is not restored


async def _prepared_revocation(
    worker: OwnerRecordRecovery, owner: RuntimeIncarnation, binding: BindingSpec
) -> PreparedSource:
    for _ in range(4):
        [prepared] = await worker.scanner.prepare(owner, binding.machine)
        if prepared.unproven_inputs:
            return prepared
        assert prepared.batch.checkpoint is not None and not prepared.batch.checkpoint.complete
        await worker.scanner.store.seal(owner, prepared, uuid4(), reduce=_no_effect)
    raise AssertionError("record repair did not prepare a revocation")


def _input_key_at(path: Path, offset: int) -> object:
    row = AntigravityRecordFile(path).row_at(offset)
    assert row is not None
    return row.row.get(ROW_KEY)


async def test_committed_input_revocation_publication_retries_without_new_record_bytes(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    head, sent, rest = _legacy_bound_record(path)
    ledger = inputs_path(path)

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, _source: PreparedSource
    ) -> TimelineSeal:
        return TimelineSeal()

    owner, binding, worker = await _repair_worker(db_conn, aops_pool, path, "antigravity", project)
    await worker.recover(owner, binding.machine)
    fresh = _line({"step_index": 4, "type": "PLANNER_RESPONSE", "content": "new reply"})
    path.write_bytes(head + _line({**sent, "created_at": "2026-12-10T17:55:09Z"}) + rest + fresh)
    prepared = await _prepared_revocation(worker, owner, binding)

    companion = ledger.with_suffix(".unproven.json")
    saved = companion.with_suffix(".saved")
    companion.rename(saved)
    companion.mkdir()
    try:
        assert await worker.scanner.store.seal(owner, prepared, uuid4(), reduce=_no_effect)
    finally:
        companion.rmdir()
        saved.rename(companion)

    assert not load_ledger(ledger).unproven
    assert _input_key_at(path, len(head)) is None
    assert db_conn.execute(
        "SELECT current_offset,pending FROM runtime_record_input_bindings WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (None, True)
    db_conn.commit()
    await worker.recover(owner, binding.machine)
    assert load_ledger(ledger).unproven == frozenset({("legacy", len(head))})
    assert db_conn.execute(
        "SELECT pending FROM runtime_record_input_bindings WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (False,)
