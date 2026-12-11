from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.agents.history.runtime_locators import TimelinePending
from base.clock.tests.manual_timers import ManualTimers
from base.db.tests.identity_rows import create_agent
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.session.transcript.record_file import BLOCK_BYTES, MAX_BLOCK_BYTES
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    PrefixCheck,
    ReadBudget,
    SourceCandidate,
    SourceCut,
    pin_cut,
    prefix_observation,
    probe,
    record_identity,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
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
    StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.tests.seal_support import (
    prepare_without_read,
)

_MACHINE = "ledger-recovery-test"
_SESSION = "antigravity-session"
_KEY = "input:stable"
_BUDGET = ReadBudget(max_bytes=8192, max_rows=32, max_prefix_bytes=8192)


class _BeforeCommitError(RuntimeError):
    pass


def _put_owner(conn: psycopg.Connection, agent: int) -> RuntimeIncarnation:
    admission = RuntimeIncarnation(agent, uuid4(), uuid4())
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,'antigravity',%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, _MACHINE, admission.generation, admission.owner),
    )
    conn.commit()
    return admission


def _activate_epoch(
    conn: psycopg.Connection, owner: RuntimeIncarnation, epoch: int, start: SourceCut
) -> BindingSpec:
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs "
        "(agent_id,seq,harness,session_id,source_start,switched_by) "
        "VALUES (%s,%s,'antigravity',%s,%s,'user')",
        (owner.agent_id, epoch, _SESSION, start.position),
    )
    conn.commit()
    return BindingSpec(uuid4(), owner.agent_id, epoch, _SESSION, "antigravity", _MACHINE, 0, 1)


async def _register(
    scanner: RecordRecovery,
    owner: RuntimeIncarnation,
    binding: BindingSpec,
    main: Path,
    start: SourceCut,
    settled: SourceCut,
) -> None:
    assert await scanner.store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(RECORD, "main", main, "1", start, settled, settled),
            SourceRegistration(
                LEDGER, "ledger", inputs_path(main), "1", ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
        ),
        writer_closed=True,
    )
    for prepared in await scanner.prepare(owner, _MACHINE):
        if prepared.watermark.source_kind == RECORD:
            assert await scanner.store.seal(owner, prepared, uuid4(), reduce=_no_effect)


async def _no_effect(
    _conn: psycopg.AsyncConnection,
    _prepared: PreparedSource,
    _fresh: tuple[SourceCandidate, ...],
) -> tuple[str, ...]:
    return ()


def _sent(path: Path) -> None:
    record_sent_input(path, key=_KEY, min_offset=0, text_sha256=text_sha256("hello"), image_count=0)


def _dropped(path: Path) -> None:
    with path.open("ab") as file:
        _ = file.write(b'{"kind":"dropped","key":"input:stable"}\n')


def _scanner(pool: AsyncConnectionPool) -> RecordRecovery:
    return RecordRecovery(RecordStore(pool), budget=_BUDGET, scan_limit=10, check_interval_s=0)


def _pending(conn: psycopg.Connection, binding: BindingSpec) -> list[str]:
    row = conn.execute(
        "SELECT pending_refs FROM runtime_source_watermarks WHERE binding_id=%s AND source_kind=%s",
        (binding.binding_id, LEDGER),
    ).fetchone()
    conn.commit()
    assert row is not None
    return cast(list[str], row[0])


async def _read_ledger(scanner: RecordRecovery, owner: RuntimeIncarnation) -> list[PreparedSource]:
    return [
        prepared
        for prepared in await scanner.prepare(owner, _MACHINE)
        if prepared.watermark.source_kind == LEDGER
    ]


@pytest.mark.parametrize("terminal", ["bound", "dropped"])
async def test_input_ledger_pending_reconciles_in_the_seal_transaction(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, terminal: str
) -> None:
    assert db_conn.info.server_version // 10_000 == 17
    parent = tmp_path / "transcript_full.jsonl"
    _ = parent.write_bytes(b'{"type":"USER_INPUT","content":"hello"}\n')
    end = pin_cut(parent, parent.stat().st_size, _BUDGET)
    ledger = inputs_path(parent)
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    scanner = _scanner(aops_pool)
    await _register(scanner, owner, binding, parent, ZERO_CUT, end)
    _sent(ledger)
    _sent(ledger)
    observed: list[str] = []
    abort = False

    async def reduce(
        conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        if abort:
            proof = await conn.execute(
                "SELECT 1 FROM runtime_source_facts WHERE binding_id=%s AND fact_key=%s",
                (binding.binding_id, f"ledger-terminal:{_KEY}"),
            )
            assert await proof.fetchone() == (1,)
            raise _BeforeCommitError
        observed.extend(candidate.key for candidate in fresh)
        return ()

    [sent] = await _read_ledger(scanner, owner)
    assert await scanner.store.seal(owner, sent, uuid4(), reduce=reduce)
    [pending] = _pending(db_conn, binding)
    assert pending.startswith("ledger:0:")
    assert pending.endswith(f":sent:{_KEY}")
    transitions: dict[str, Callable[[Path], None]] = {
        "bound": lambda path: record_bound_inputs(path, {0: _KEY}),
        "dropped": _dropped,
    }
    transitions[terminal](ledger)

    owner = _put_owner(db_conn, owner.agent_id)
    scanner = _scanner(aops_pool)
    [proof] = await _read_ledger(scanner, owner)
    abort = True
    with pytest.raises(_BeforeCommitError):
        _ = await scanner.store.seal(owner, proof, uuid4(), reduce=reduce)
    assert _pending(db_conn, binding) == [pending]
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_source_facts WHERE binding_id=%s AND source_kind=%s",
        (binding.binding_id, LEDGER),
    ).fetchone() == (0,)
    db_conn.commit()
    abort = False
    [proof] = await _read_ledger(scanner, owner)
    assert await scanner.store.seal(owner, proof, uuid4(), reduce=reduce)
    assert _pending(db_conn, binding) == []

    _sent(ledger)
    [duplicate] = await _read_ledger(scanner, owner)
    assert await scanner.store.seal(owner, duplicate, uuid4(), reduce=reduce)
    assert _pending(db_conn, binding) == []
    assert observed == ([f"bound:{_KEY}"] if terminal == "bound" else [])


async def test_input_ledger_bound_fact_belongs_to_its_original_record_interval(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    parent = tmp_path / "transcript_full.jsonl"
    _ = parent.write_bytes(b'{"type":"USER_INPUT","content":"hello"}\n')
    end = pin_cut(parent, parent.stat().st_size, _BUDGET)
    ledger = inputs_path(parent)
    owner = _put_owner(db_conn, create_agent(db_conn))
    first = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    scanner = _scanner(aops_pool)
    await _register(scanner, owner, first, parent, ZERO_CUT, end)
    await scanner.store.close(owner, first, {RECORD: end})
    _ = db_conn.execute(
        "UPDATE agent_harness_epochs SET ended_at=clock_timestamp(), source_end=%s "
        "WHERE agent_id=%s AND seq=0",
        (end.position, owner.agent_id),
    )
    db_conn.commit()
    owner = _put_owner(db_conn, owner.agent_id)
    again = _activate_epoch(db_conn, owner, 1, end)
    await _register(scanner, owner, again, parent, end, end)
    _sent(ledger)
    record_bound_inputs(ledger, {0: _KEY})
    observed: list[tuple[int, str]] = []

    async def reduce(
        _conn: psycopg.AsyncConnection, prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
    ) -> tuple[str, ...]:
        observed.extend((prepared.binding.epoch, candidate.key) for candidate in fresh)
        return ()

    batches = await _read_ledger(scanner, owner)
    assert {batch.binding.epoch for batch in batches} == {0, 1}
    for batch in batches:
        assert await scanner.store.seal(owner, batch, uuid4(), reduce=reduce)
    assert _pending(db_conn, first) == _pending(db_conn, again) == []
    assert observed == [(0, f"bound:{_KEY}")]


@pytest.mark.parametrize("interleave_appends", [False, True])
async def test_large_record_prefix_resumes_across_bounded_seals_and_restarts(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    interleave_appends: bool,
) -> None:
    assert db_conn.info.server_version // 10_000 == 17
    parent = tmp_path / "record.jsonl"
    _ = parent.write_bytes(b'{"x":0}\n' * 6)
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    store = RecordStore(aops_pool)
    assert await store.register(
        owner,
        binding,
        sources=(SourceRegistration(RECORD, "main", parent, "1", ZERO_CUT, ZERO_CUT, ZERO_CUT),),
        writer_closed=True,
    )
    offsets: list[int | None] = []
    budget = ReadBudget(max_bytes=100, max_rows=2, max_prefix_bytes=20)

    async def reduce(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        offsets.extend(item.main_offset for item in fresh)
        return ()

    async def replay_once(incarnation: RuntimeIncarnation) -> bool:
        scanner = RecordRecovery(
            RecordStore(aops_pool), budget=budget, scan_limit=10, check_interval_s=0
        )
        wakes = await scanner.wake_ids(_MACHINE)
        if not wakes:
            return False
        assert wakes == [incarnation.agent_id]
        [batch] = await scanner.prepare(incarnation, _MACHINE)
        _ = await scanner.store.seal(incarnation, batch, uuid4(), reduce=reduce)
        return True

    initial_batches = 2 if interleave_appends else 3
    for _ in range(initial_batches):
        assert await replay_once(owner)
    assert offsets == list(range(0, initial_batches * 16, 8))
    owner = _put_owner(db_conn, owner.agent_id)

    async def append_while_replaying() -> int:
        for _ in range(8):
            with parent.open("ab") as append:
                _ = append.write(b'{"x":1}\n')
            assert await replay_once(owner)
        assert len(offsets) > initial_batches * 2
        for _ in range(14):
            if not await replay_once(owner):
                break
        return 14

    async def append_after_idle() -> int:
        assert not await replay_once(owner)
        with parent.open("ab") as append:
            _ = append.write(b'{"x":1}\n')
        for _ in range(2):
            assert await replay_once(owner)
            assert offsets == [0, 8, 16, 24, 32, 40]
        assert await replay_once(owner)
        return 7

    expected_rows = (
        await append_while_replaying() if interleave_appends else await append_after_idle()
    )
    assert offsets == list(range(0, expected_rows * 8, 8))
    assert not await replay_once(owner)
    assert db_conn.execute(
        "SELECT complete_position,ordinal FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind=%s",
        (binding.binding_id, RECORD),
    ).fetchone() == (expected_rows * 8, expected_rows)
    db_conn.commit()


async def test_owner_recovery_unbounded_prefix_seals_large_grown_file_in_one_db_commit(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "large-rollout.jsonl"
    row = b'{"type":"event","payload":"' + b"a" * 4096 + b'"}\n'
    initial_rows = 800
    _ = parent.write_bytes(row * initial_rows)
    initial_size = parent.stat().st_size
    assert initial_size > 3 * 1024 * 1024

    budget = ReadBudget(
        max_bytes=BLOCK_BYTES,
        max_rows=256,
        max_prefix_bytes=None,
        max_row_bytes=MAX_BLOCK_BYTES,
    )
    initial_cut = pin_cut(parent, initial_size, budget)
    initial_stamp = probe(parent)
    assert initial_stamp is not None

    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    store = RecordStore(aops_pool)
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(RECORD, "main", parent, "1", ZERO_CUT, initial_cut, initial_cut),
        ),
        writer_closed=True,
    )
    _ = db_conn.execute(
        "UPDATE runtime_source_watermarks SET observation=%s "
        "WHERE binding_id=%s AND source_kind=%s",
        (
            prefix_observation(
                PrefixCheck(initial_stamp, initial_cut, initial_cut, None), repr(initial_stamp)
            ),
            binding.binding_id,
            RECORD,
        ),
    )
    db_conn.commit()

    appended = b'{"type":"event","payload":"tail-turn"}\n'
    with parent.open("ab") as handle:
        _ = handle.write(appended)

    offsets: list[int | None] = []
    seal_calls = 0

    def next_seal_id() -> UUID:
        nonlocal seal_calls
        seal_calls += 1
        return uuid4()

    async def reduce(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        offsets.extend(item.main_offset for item in fresh)
        return ()

    scanner = RecordRecovery(store, budget=budget, scan_limit=10, check_interval_s=0)
    await OwnerRecordRecovery(scanner, reduce, next_seal_id).recover(owner, _MACHINE)

    assert seal_calls == 1
    assert offsets == [initial_size]
    assert await scanner.wake_ids(_MACHINE) == []
    assert db_conn.execute(
        "SELECT complete_position,ordinal FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind=%s",
        (binding.binding_id, RECORD),
    ).fetchone() == (initial_size + len(appended), initial_rows + 1)
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_source_seals WHERE binding_id=%s AND source_kind=%s",
        (binding.binding_id, RECORD),
    ).fetchone() == (1,)
    db_conn.commit()


async def test_record_timeline_seal_clears_external_timeline_pending_and_uses_partial_index(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
) -> None:
    import json

    from psycopg.types.json import Jsonb

    from agent.ownership.hosted import admit_record_writer
    from base.agents.inbox.rows import list_pending_inbounds
    from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
    from base.agents.messages.inbound import (
        EXTERNAL_ATTEMPT_EPOCH,
        EXTERNAL_DEFERRED,
        EXTERNAL_TIMELINE_PENDING,
    )
    from base.api_contracts.user_delivery import UserDeliveryMode
    from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX
    from base.lm.harness.session.transcript.record_file import UnreadRows
    from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline

    agent_id = create_agent(db_conn)
    session_id = "codex-timeline-pending-seal"
    _ = db_conn.execute(
        "INSERT INTO schema_migrations (name) VALUES (%s) ON CONFLICT DO NOTHING",
        (RUNTIME_TIMELINE_INDEX,),
    )
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness) "
        "VALUES (%s,'idling',%s,'codex') ON CONFLICT (id) DO UPDATE "
        "SET status='idling',machine=EXCLUDED.machine,harness='codex'",
        (agent_id, _MACHINE),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs "
        "(agent_id,seq,harness,session_id,source_start,switched_by) "
        "VALUES (%s,0,'codex',%s,0,'birth')",
        (agent_id, session_id),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id,epoch,context_id,active) "
        "VALUES (%s,0,gen_random_uuid(),TRUE)",
        (agent_id,),
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,content,kind,source,status) "
        "SELECT %s,'old','chat','user','done' FROM generate_series(1, 2000)",
        (agent_id,),
    )
    chat_row_res = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,content,kind,source,status,claimed_at,payload) "
        "VALUES (%s,'hello v2','chat','user','done',now(),%s) RETURNING id",
        (
            agent_id,
            Jsonb(
                {
                    INPUT_KEY_FIELD: "inbound-v2-pending",
                    EXTERNAL_ATTEMPT_EPOCH: 0,
                    EXTERNAL_TIMELINE_PENDING: True,
                }
            ),
        ),
    ).fetchone()
    assert chat_row_res is not None
    chat_id = cast(int, chat_row_res[0])
    db_conn.commit()
    _ = db_conn.execute("ANALYZE inbound_messages")
    db_conn.commit()

    owner = await admit_record_writer(aops_pool, agent_id, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None

    plan_text = "\n".join(
        cast(str, row[0])
        for row in db_conn.execute(
            "EXPLAIN SELECT ib.id FROM inbound_messages ib "
            "WHERE ib.agent_id = %s AND ib.kind = 'chat' "
            "AND (ib.status = 'pending' OR (ib.status = 'claimed' "
            "  AND ib.payload->>'native_claim_lease' IS NULL "
            "  AND NOT COALESCE(ib.payload ? %s, false)) "
            "  OR (ib.status = 'done' AND (ib.payload ? 'external_timeline_pending')))",
            (agent_id, EXTERNAL_DEFERRED),
        ).fetchall()
    )
    db_conn.commit()
    assert "idx_inbound_per_agent_timeline_pending" in plan_text

    assert [row.id for row in list_pending_inbounds(db_conn, agent_id)] == [chat_id]

    from datetime import UTC, datetime

    rollout = tmp_path / f"rollout-2026-12-02T14-00-00-{session_id}.jsonl"
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    _ = rollout.write_bytes(
        (
            json.dumps(
                {
                    "timestamp": now_iso,
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "turn-1",
                        "started_at_ms": 1764684001000,
                        "completed_at_ms": 1764684001000,
                        "item": {
                            "type": "UserMessage",
                            "id": "codex-user-1",
                            "client_id": "inbound-v2-pending",
                            "content": [{"type": "text", "text": "hello v2"}],
                        },
                    },
                }
            )
            + "\n"
        ).encode()
    )

    binding = BindingSpec(uuid4(), agent_id, 0, session_id, "codex", _MACHINE, 0, 1)
    store = RecordStore(
        aops_pool,
        produce_timeline=RecordTimeline(UserDeliveryMode.SDK, UnreadRows()),
    )
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                RECORD, f"codex:{session_id}", rollout, session_id, ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
        ),
        writer_closed=True,
    )
    scanner = RecordRecovery(
        store,
        budget=ReadBudget(
            max_bytes=BLOCK_BYTES,
            max_rows=256,
            max_prefix_bytes=None,
            max_row_bytes=MAX_BLOCK_BYTES,
        ),
        scan_limit=10,
        check_interval_s=0,
    )
    await OwnerRecordRecovery(scanner, _no_effect, uuid4).recover(owner, _MACHINE)

    assert list_pending_inbounds(db_conn, agent_id) == []
    payload_row = db_conn.execute(
        "SELECT payload FROM inbound_messages WHERE id=%s", (chat_id,)
    ).fetchone()
    assert payload_row is not None and isinstance(payload_row[0], dict)
    assert EXTERNAL_TIMELINE_PENDING not in payload_row[0]
    kinds = [
        r[0]
        for r in db_conn.execute(
            "SELECT kind FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq", (agent_id,)
        ).fetchall()
    ]
    db_conn.commit()
    assert "input" in kinds


@pytest.mark.parametrize("damage", ["grown", "nul", "missing-newline", "append"])
async def test_live_recovery_resumes_from_committed_rows(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    damage: str,
) -> None:
    parent = tmp_path / "transcript_full.jsonl"
    first = b'{"type":"GENERIC","step_index":1,"content":"before"}\n'
    second = b'{"type":"GENERIC","step_index":2,"content":"other"}\n'
    last = b'{"type":"GENERIC","step_index":3,"content":"last committed"}\n'
    fresh = b'{"type":"GENERIC","step_index":4,"content":"next"}\n'
    committed = first + second + last
    reduced: list[object] = []
    indexed: list[object] = []

    async def reduce(
        _conn: psycopg.AsyncConnection, _prepared: PreparedSource, rows: tuple[SourceCandidate, ...]
    ) -> tuple[str, ...]:
        reduced.extend(row.data["step_index"] for row in rows)
        return ()

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, prepared: PreparedSource
    ) -> TimelineSeal:
        indexed.extend(row.data["step_index"] for row in prepared.batch.candidates)
        return TimelineSeal()

    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    store = RecordStore(aops_pool, produce_timeline=prepare_without_read(project))
    scanner = RecordRecovery(store, budget=_BUDGET, scan_limit=10, check_interval_s=0)
    _ = parent.write_bytes(committed)
    await _register(scanner, owner, binding, parent, ZERO_CUT, ZERO_CUT)
    _ = db_conn.execute(
        "UPDATE runtime_source_facts SET fact_key=source_offset::text "
        "WHERE binding_id=%s AND fact_key LIKE 'record-id:%%'",
        (binding.binding_id,),
    )
    db_conn.commit()
    if damage == "grown":
        first = first.replace(b"before", b"after rewrite")
    elif damage == "nul":
        first = b"\x00" * len(first)
    elif damage == "missing-newline":
        first = first.removesuffix(b"\n")
    replay = second if damage == "grown" else b""
    _ = parent.write_bytes(first + second + last + fresh + replay)

    recovery = OwnerRecordRecovery(scanner, reduce, uuid4)
    await recovery.recover(owner, _MACHINE)
    await recovery.recover(owner, _MACHINE)
    assert reduced == [4]
    assert indexed == [1, 2, 3, 4]
    audits = db_conn.execute(
        "SELECT attributes->>'binding_id', attributes->>'old_position', "
        "attributes->>'anchor_position', attributes->>'new_position' "
        "FROM audit_events WHERE agent_id=%s AND event_name='record_recovery_reanchored'",
        (owner.agent_id,),
    ).fetchall()
    db_conn.commit()
    if damage == "append":
        assert audits == []
    else:
        assert audits == [
            (
                str(binding.binding_id),
                str(len(committed)),
                "0",
                str(parent.stat().st_size),
            )
        ]
    with parent.open("ab") as handle:
        if damage == "grown":
            _ = handle.write(last.replace(b"last committed", b"revised duplicate"))
        _ = handle.write(b'{"type":"GENERIC","step_index":5,"content":"normal append"}\n')
    await recovery.recover(owner, _MACHINE)
    assert reduced == [4, 5]
    assert indexed == [1, 2, 3, 4, 5]


async def test_stalled_source_alert_survives_changes_to_the_failure_fingerprint(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    parent = tmp_path / "transcript_full.jsonl"
    initial = b'{"type":"GENERIC","step_index":1}\n'
    _ = parent.write_bytes(initial)
    cut = pin_cut(parent, len(initial), _BUDGET)
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    scanner = _scanner(aops_pool)
    timers = ManualTimers()
    scanner.set_timers(timers)
    await _register(scanner, owner, binding, parent, ZERO_CUT, cut)

    for attempt in range(11):
        _ = parent.write_bytes(b"x" * (len(initial) + attempt))
        assert await scanner.prepare(owner, _MACHINE) == []
        timers.advance(30)
    [alert] = loguru_records.extras(event="record_recovery_stalled")
    assert alert["binding_id"] == str(binding.binding_id)
    _ = parent.write_bytes(initial + b'{"type":"GENERIC","step_index":2}\n')
    resumed = await scanner.prepare(owner, _MACHINE)
    assert resumed
    for prepared in resumed:
        assert await scanner.store.seal(owner, prepared, uuid4(), reduce=_no_effect)
        scanner.note_seal_result(prepared)
    timers.advance(300)
    _ = parent.write_bytes(b"invalid")
    assert await scanner.prepare(owner, _MACHINE) == []
    assert loguru_records.extras(event="record_recovery_stalled") == [alert]


@pytest.mark.parametrize("replay_order", ["none", "before", "after"])
async def test_reanchor_revises_pending_row_in_place(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, replay_order: str
) -> None:
    parent = tmp_path / "transcript_full.jsonl"
    before = b'{"type":"GENERIC","step_index":1,"content":"short"}\n'
    after = before.replace(b"short", b"rewritten and much longer")
    _ = parent.write_bytes(before)
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    scanner = RecordRecovery(
        RecordStore(aops_pool), budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0
    )
    await _register(scanner, owner, binding, parent, ZERO_CUT, ZERO_CUT)
    turn = uuid4()
    ref = TimelinePending(0, len(before), sha256(before).hexdigest(), turn)
    _ = db_conn.execute(
        "UPDATE runtime_source_watermarks SET pending_refs=%s WHERE binding_id=%s AND source_kind='record'",
        ([ref.ref()], binding.binding_id),
    )
    db_conn.commit()

    _ = parent.write_bytes(after + b'{"type":"GENERIC","step_index":2,"content":"new"}\n')
    [prepared] = await scanner.prepare(owner, _MACHINE)
    [(relocated, row)] = prepared.timeline_pending
    revised = TimelinePending(
        0, len(after), sha256(after).hexdigest(), turn, record_identity("antigravity", row.data)
    )
    assert relocated == revised
    assert row.data["content"] == "rewritten and much longer"
    assert [candidate.data["step_index"] for candidate in prepared.batch.candidates] == [2]
    assert await scanner.store.seal(owner, prepared, uuid4(), reduce=_no_effect)
    assert db_conn.execute(
        "SELECT pending_refs FROM runtime_source_watermarks WHERE binding_id=%s AND source_kind='record'",
        (binding.binding_id,),
    ).fetchone() == ([revised.ref()],)
    db_conn.commit()

    third = after.replace(b"much longer", b"longer again")
    leading = before if replay_order == "before" else b""
    trailing = before if replay_order == "after" else b""
    _ = parent.write_bytes(
        leading + third + trailing + b'{"type":"GENERIC","step_index":2,"content":"new"}\n'
    )
    [prepared] = await scanner.prepare(owner, _MACHINE)
    [(relocated_again, candidate)] = prepared.timeline_pending
    assert candidate.data["content"] == "rewritten and longer again"
    assert relocated_again == replace(
        revised, start=len(leading), end=len(leading + third), digest=sha256(third).hexdigest()
    )
    assert all(row.data["step_index"] != 1 for row in prepared.batch.candidates)
    assert await scanner.store.seal(owner, prepared, uuid4(), reduce=_no_effect)
    [retry] = await scanner.prepare(owner, _MACHINE)
    assert tuple(ref for ref, _ in retry.timeline_pending) == (relocated_again,)


async def test_seal_deferrals_alert_and_reset_after_a_commit(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    parent = tmp_path / "transcript_full.jsonl"
    _ = parent.write_bytes(b'{"type":"GENERIC","step_index":1}\n')
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_epoch(db_conn, owner, 0, ZERO_CUT)
    scanner = _scanner(aops_pool)
    timers = ManualTimers()
    scanner.set_timers(timers)
    await _register(scanner, owner, binding, parent, ZERO_CUT, ZERO_CUT)
    with parent.open("ab") as handle:
        _ = handle.write(b'{"type":"GENERIC","step_index":2}\n')
    blocked = True

    async def reduce(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        _rows: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        if blocked:
            raise StaleSourceError("seal is contended")
        return ()

    recovery = OwnerRecordRecovery(scanner, reduce, uuid4)
    for _ in range(11):
        await recovery.recover(owner, _MACHINE)
        timers.advance(30)
    [alert] = loguru_records.extras(event="record_recovery_stalled")
    assert alert["binding_id"] == str(binding.binding_id)
    assert alert["reason"] == "seal is contended"
    blocked = False
    await recovery.recover(owner, _MACHINE)
    blocked = True
    timers.advance(60)
    with parent.open("ab") as handle:
        _ = handle.write(b'{"type":"GENERIC","step_index":3}\n')
    await recovery.recover(owner, _MACHINE)
    assert loguru_records.extras(event="record_recovery_stalled") == [alert]
