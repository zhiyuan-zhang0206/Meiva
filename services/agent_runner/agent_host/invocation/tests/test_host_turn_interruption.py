import json
from asyncio import CancelledError
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import IntegrityError
from threading import Lock
from uuid import UUID, uuid5

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.agents.runtime_events.host_provider_writer import (
    acquire_provider_writer,
    holds_provider_writer,
    provider_writer_pending,
    release_provider_writer,
)
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    capture_claude_record_floor,
)
from base.lm.harness.claude.transcript.window import project_record_path
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_turn_interruption import (
    AgyTurnInterruption,
    agy_isolation_digest,
    dry_run_unknown_agy_turn,
    interrupt_unknown_agy_turn,
    prepare_agy_interruption,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_store import write_work_step
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostAgyStopWithoutProjectionError,
    HostTurnFailure,
    HostTurnInput,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    prove_host_turn,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig

_LEGACY_TURNS = """
CREATE TABLE host_turns (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    inbox_operation_id TEXT NOT NULL UNIQUE CHECK (length(inbox_operation_id) = 64),
    receipt_digest TEXT NOT NULL CHECK (length(receipt_digest) = 64),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    status TEXT NOT NULL,
    result_json TEXT,
    publication_id INTEGER UNIQUE REFERENCES agent_publications (id),
    publication_key BLOB UNIQUE CHECK (publication_key IS NULL OR length(publication_key) = 32),
    failure_reason TEXT,
    CHECK (inbox_id > 0),
    CHECK ((publication_id IS NULL) = (publication_key IS NULL)),
    CHECK (publication_id IS NULL OR status = 'completed'),
    CHECK (
        (status = 'running' AND result_json IS NULL AND failure_reason IS NULL)
        OR (status = 'completed' AND result_json IS NOT NULL AND failure_reason IS NULL)
        OR (status = 'failed' AND result_json IS NULL AND failure_reason IS 'not_submitted')
        OR (
            status = 'reconciliation_required' AND result_json IS NULL
            AND (failure_reason IS 'execution_uncertain' OR failure_reason IS 'daemon_restart')
        )
    )
) STRICT
"""
_SESSION = "00000000-0000-4000-b000-00000000f028"
_EVIDENCE = "45" * 32
_CONFIRMED = HostTurnResult(
    harness="antigravity",
    session_id=_SESSION,
    provider_turn_id="agy:549",
    evidence_ref="fixture-confirmed",
    reply_ref="fixture-confirmed",
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _now() -> datetime:
    return datetime(2026, 12, 14, tzinfo=UTC)


def _host(path: Path) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    config = HostLocalNode(path, path / "node.db", log, "mini", False, 2, Lock())
    return HostLocalWrites(config, lambda _, target: target == AGENT, _Wake())


def _inbound(text: str) -> InboundRequest:
    return InboundRequest(
        AGENT, 0, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
    )


def _append_claude_closed_turn(
    path: Path, receipt: DeliveryReceipt, *, parent: str | None, side: str, text: str
) -> None:
    common = {"sessionId": _SESSION, "isSidechain": False, "timestamp": _now().isoformat()}
    input_id = key_uuid(receipt.inbox_operation_id)
    final_id, end_id = (
        str(uuid5(UUID(input_id), suffix)) for suffix in ("assistant-final", "assistant-end")
    )
    assistant = {**common, "type": "assistant"}
    message = {"role": "assistant", "id": f"msg_{final_id}", "model": "claude-fixture"}
    latch = {"type": "isolation-latch", "sessionId": _SESSION, "side": side}
    rows = (
        {
            **common,
            "type": "user",
            "uuid": input_id,
            "parentUuid": parent,
            "message": {"role": "user", "content": f"User input for {text}"},
        },
        latch,
        {
            **assistant,
            "uuid": final_id,
            "parentUuid": input_id,
            "apiBlockIndex": 0,
            "message": {
                **message,
                "stop_reason": None,
                "content": [{"type": "text", "text": f"{DISPLAY_TO_USER}\n{text}"}],
            },
        },
        latch,
        {
            **assistant,
            "uuid": end_id,
            "parentUuid": final_id,
            "apiBlockIndex": 1,
            "message": {
                **message,
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "thinking": "fixture-private"}],
            },
        },
        latch,
        {"type": "file-history-delta"},
    )
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    with path.open("ab") as record:
        _ = record.write(data)


def _claude_result(evidence: ClaudeHostRecord) -> HostTurnResult:
    reference = evidence.model_dump_json()
    return HostTurnResult(
        harness="claude_code",
        session_id=evidence.session_id,
        provider_turn_id=evidence.turn_id,
        evidence_ref=reference,
        reply_ref=reference,
        reply_mode="prefix",
    )


async def _assert_claude_reply(
    turns: HostTurnExecutor, receipt: DeliveryReceipt, turn: HostTurnRecord | None, text: str
) -> None:
    assert turn is not None and turn.status is HostTurnStatus.COMPLETED
    assert turn.matches(receipt) and turn.publication_id is not None
    assert await turns.read_reply(AGENT, receipt.inbox_id) == text


@pytest.mark.parametrize("side", ["connectors", "web"])
async def test_cold_recovery_publishes_the_original_claude_reply_and_resumes_the_inbox(
    tmp_path: Path, side: str
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    receipt = writes.accept(_inbound("Recover this public reply")).receipt
    successor = writes.accept(_inbound("Process the next input")).receipt
    provider, workspace = home / "claude", home / "workspace"
    path = project_record_path(provider, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    attempts: list[DeliveryReceipt] = []

    async def interrupted(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt)
        _append_claude_closed_turn(
            path, turn.inbound.receipt, parent=None, side=side, text="Recovered reply"
        )
        raise CancelledError

    earlier = HostTurnExecutor(writes, interrupted, _now)
    with pytest.raises(CancelledError):
        _ = await earlier.run_next(AGENT)
    original = path.read_bytes()

    config = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(home)},
        home / "never-launch",
        provider,
    )
    reopened = _host(home)
    adapter = HostHarnessAdapter({AGENT: config}, reopened, clock=system_clock())

    async def execute_next(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt)
        assert turn.inbound.receipt == successor and turn.previous == result
        floor = capture_claude_record_floor(provider, workspace, _SESSION)
        assert isinstance(floor, ClaudeRecordFloor)
        _append_claude_closed_turn(
            path, successor, parent=evidence.stop_id, side=side, text="Next reply"
        )
        return _claude_result(
            prove_host_turn(
                provider, workspace, _SESSION, successor.inbox_operation_id, floor=floor
            )
        )

    turns = HostTurnExecutor(reopened, execute_next, _now, adapter.read_reply)
    pending = turns.recover(AGENT)
    assert pending is not None and pending.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert pending.failure_reason is HostTurnFailure.DAEMON_RESTART and pending.matches(receipt)
    assert pending.publication_id is None
    assert await turns.run_next(AGENT) is None
    assert turns.read(AGENT, successor.inbox_id) is None

    evidence = prove_host_turn(provider, workspace, _SESSION, receipt.inbox_operation_id)
    result = _claude_result(evidence)
    settled = turns.reconcile(AGENT, receipt.inbox_id, proven_outcome=result)
    await _assert_claude_reply(turns, receipt, settled, "Recovered reply")
    assert path.read_bytes() == original
    with reopened.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (1,)

    await _assert_claude_reply(turns, successor, await turns.run_next(AGENT), "Next reply")
    assert await turns.read_reply(AGENT, receipt.inbox_id) == "Recovered reply"
    assert await turns.run_next(AGENT) is None and attempts == [receipt, successor]


async def _seed(
    path: Path, *, legacy: bool = True
) -> tuple[HostLocalWrites, AgyTurnInterruption, DeliveryReceipt]:
    writes = _host(path)
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    if legacy:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = conn.execute(_LEGACY_TURNS)

    first = writes.accept(_inbound("establish resident")).receipt
    writer = uuid5(AGENT, first.inbox_operation_id)
    second = writes.accept(_inbound("submission whose outcome is unknown")).receipt

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt == first:
            with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
                acquire_provider_writer(conn, writer=writer, generation=0)
            return _CONFIRMED
        assert turn.inbound.receipt == second
        assert turn.previous == _CONFIRMED
        raise RuntimeError("connection lost after submission")

    turns = HostTurnExecutor(writes, execute, _now, isolate_writer=_writer_survives)
    assert (await turns.run_next(AGENT)) is not None
    pending = await turns.run_next(AGENT)
    assert pending and pending.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    request = AgyTurnInterruption(
        agent=AGENT,
        generation=0,
        writer=writer,
        writer_inbox_id=first.inbox_id,
        session_id=_SESSION,
        inbox_id=second.inbox_id,
        operation_id=second.inbox_operation_id,
        receipt_digest=second.digest,
        operator=f"operator:{CLUSTER}",
        decision="interrupt_without_replay",
        decided_at=_now(),
        isolation_sha256=_EVIDENCE,
    )
    return writes, request, second


def _verify_isolation(interruption: AgyTurnInterruption) -> str:
    assert interruption.isolation_sha256 == _EVIDENCE
    return _EVIDENCE


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-journal", "new-journal"])
async def test_offline_interruption_preserves_receipt_and_resumes_only_new_input(
    tmp_path: Path, legacy: bool
) -> None:
    writes, request, previous_receipt = await _seed(tmp_path, legacy=legacy)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("CREATE INDEX turn_status_lookup ON host_turns(status)")
        _ = conn.execute("""
            CREATE TRIGGER preserve_completed_turn BEFORE UPDATE ON host_turns
            WHEN OLD.status = 'completed' BEGIN SELECT RAISE(ABORT, 'completed turn is sealed'); END
        """)
        _ = conn.execute("""
            CREATE TABLE host_turn_cancel_requests (
                inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id)
            ) STRICT
        """)
        _ = conn.execute("INSERT INTO host_turn_cancel_requests VALUES (?)", (request.inbox_id,))
        if legacy:
            with pytest.raises(IntegrityError, match="CHECK"):
                _ = conn.execute(
                    """
                    UPDATE host_turns SET status='failed', failure_reason='interrupted'
                    WHERE inbox_id=?
                """,
                    (request.inbox_id,),
                )
    resumed = writes.accept(_inbound("a distinct message")).receipt
    sent: list[HostTurnInput] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        sent.append(turn)
        return _CONFIRMED.model_copy(update={"reply_ref": None, "provider_turn_id": "agy:999"})

    before = HostTurnExecutor(writes, execute, _now)
    assert await before.run_next(AGENT) is None
    settled = interrupt_unknown_agy_turn(writes, request, verify_isolation=_verify_isolation)
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED and settled.cancel_requested
    assert settled.result is None and settled.publication_id is None
    assert settled.matches(previous_receipt)
    with pytest.raises(ValueError, match="latest unresolved"):
        _ = interrupt_unknown_agy_turn(writes, request, verify_isolation=_verify_isolation)

    reopened = _host(tmp_path)
    _assert_reopened_journal(reopened)
    assert (
        reopened.accept(_inbound("submission whose outcome is unknown")).receipt == previous_receipt
    )
    cold = HostTurnExecutor(reopened, execute, _now)
    assert cold.recover(AGENT) is None
    assert cold.read(AGENT, request.inbox_id) == settled
    assert (await cold.run_next(AGENT)) is not None
    assert len(sent) == 1 and sent[0].inbound.receipt == resumed and sent[0].previous == _CONFIRMED
    assert await cold.run_next(AGENT) is None


@pytest.mark.parametrize("upgrade_blocked", [False, True])
async def test_automatic_interruption_preserves_legacy_work_and_timing(
    tmp_path: Path, upgrade_blocked: bool
) -> None:
    writes = _host(tmp_path)
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(_LEGACY_TURNS)
        if upgrade_blocked:
            _ = conn.execute("CREATE VIEW turn_view AS SELECT inbox_id FROM host_turns")
    first = writes.accept(_inbound("previous sealed input")).receipt
    interrupted = writes.accept(_inbound("stop without projection")).receipt
    successor = writes.accept(_inbound("next input")).receipt
    step = TimelineItem(item_id="work:1", kind="agent_code", source="read_file", payload="")
    attempts: list[DeliveryReceipt] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        receipt = turn.inbound.receipt
        attempts.append(receipt)
        if receipt == first:
            return _CONFIRMED
        assert turn.previous == _CONFIRMED
        if receipt == interrupted:
            with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
                assert write_work_step(conn, 0, interrupted.inbox_id, step, now=_now())
            raise HostAgyStopWithoutProjectionError("missing projection")
        return _CONFIRMED.model_copy(update={"reply_ref": None, "provider_turn_id": "agy:999"})

    turns = HostTurnExecutor(writes, execute, _now)
    proven = await turns.run_next(AGENT)
    assert proven is not None and proven.result == _CONFIRMED
    stopped = await turns.run_next(AGENT)
    assert stopped is not None and stopped.matches(interrupted) and stopped.result is None
    _assert_preserved_work_and_timing(turns, interrupted.inbox_id, step, upgrade_blocked)
    if upgrade_blocked:
        assert stopped.status is HostTurnStatus.RECONCILIATION_REQUIRED
        assert await turns.run_next(AGENT) is None and attempts == [first, interrupted]
        return
    assert stopped.status is HostTurnStatus.FAILED
    assert stopped.failure_reason is HostTurnFailure.INTERRUPTED
    following = await turns.run_next(AGENT)
    assert following is not None and following.matches(successor)
    assert await turns.run_next(AGENT) is None and attempts == [first, interrupted, successor]


def _assert_preserved_work_and_timing(
    turns: HostTurnExecutor, inbox_id: int, step: TimelineItem, upgrade_blocked: bool
) -> None:
    (entry,) = turns.read_page(AGENT, after_id=inbox_id - 1, limit=1)
    assert entry.work_steps == (step,) and entry.timing is not None
    assert (entry.timing[1] is None) == upgrade_blocked
    with turns.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert object_of(conn.execute("PRAGMA foreign_key_check").fetchall) == []
        assert object_of(conn.execute("SELECT count(*) FROM agent_publications").fetchone) == (1,)
        if upgrade_blocked:
            assert object_of(conn.execute("SELECT count(*) FROM turn_view").fetchone) == (2,)


def _assert_reopened_journal(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not provider_writer_pending(conn)
        assert object_of(conn.execute("PRAGMA foreign_key_check").fetchall) == []
        assert object_of(conn.execute("PRAGMA integrity_check").fetchall) == [("ok",)]
        assert object_of(
            conn.execute("""
            SELECT name FROM sqlite_schema
            WHERE name IN ('turn_status_lookup', 'preserve_completed_turn') ORDER BY name
        """).fetchall
        ) == [("preserve_completed_turn",), ("turn_status_lookup",)]
        assert object_of(conn.execute("SELECT count(*) FROM agent_publications").fetchone) == (1,)


@pytest.mark.parametrize(
    ("update", "error"),
    [
        ({"generation": 1}, "writable Host generation"),
        ({"writer": OTHER_AGENT}, "writer and confirmed session"),
        ({"writer_inbox_id": 2}, "writer and confirmed session"),
        ({"session_id": "different-session"}, "writer and confirmed session"),
        ({"receipt_digest": "fe" * 32}, "latest unresolved"),
        ({"operation_id": "fe" * 32}, "latest unresolved"),
        ({"inbox_id": 1}, "latest unresolved"),
        ({"operator": "operator:different"}, "cluster's operator"),
    ],
)
async def test_interruption_rejects_wrong_scope(
    tmp_path: Path, update: dict[str, object], error: str
) -> None:
    writes, request, _ = await _seed(tmp_path)
    wrong = AgyTurnInterruption.model_validate(request.model_dump() | update)
    with pytest.raises(ValueError, match=error):
        _ = interrupt_unknown_agy_turn(writes, wrong, verify_isolation=_verify_isolation)
    with pytest.raises(NotCurrentHostError):
        _ = interrupt_unknown_agy_turn(
            writes,
            request.model_copy(update={"agent": OTHER_AGENT}),
            verify_isolation=_verify_isolation,
        )
    _assert_original(writes, request)


def _assert_original(writes: HostLocalWrites, request: AgyTurnInterruption) -> None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert holds_provider_writer(conn, writer=request.writer, generation=0)
        assert object_of(
            conn.execute(
                """
            SELECT status,failure_reason FROM host_turns WHERE inbox_id=?
        """,
                (request.inbox_id,),
            ).fetchone
        ) == ("reconciliation_required", "execution_uncertain")
        assert object_of(
            conn.execute("""
            SELECT sql FROM sqlite_schema WHERE name='host_turns'
        """).fetchone
        ) == (_LEGACY_TURNS.lstrip(),)


async def test_writer_isolation_and_the_exact_writer_are_required(tmp_path: Path) -> None:
    writes, request, _ = await _seed(tmp_path)
    with pytest.raises(ValueError, match="isolation evidence"):
        _ = interrupt_unknown_agy_turn(writes, request, verify_isolation=lambda _: "00" * 32)
    _assert_original(writes, request)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        release_provider_writer(conn, writer=request.writer, generation=0)
        acquire_provider_writer(conn, writer=OTHER_AGENT, generation=0)
    with pytest.raises(ValueError, match="exact reserved writer"):
        _ = interrupt_unknown_agy_turn(writes, request, verify_isolation=_verify_isolation)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        release_provider_writer(conn, writer=OTHER_AGENT, generation=0)
        acquire_provider_writer(conn, writer=request.writer, generation=0)
    _assert_original(writes, request)


async def test_interruption_rolls_back_settlement_and_schema_on_release_failure(
    tmp_path: Path,
) -> None:
    writes, request, _ = await _seed(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("""
            CREATE TRIGGER block_provider_release BEFORE DELETE ON host_provider_writer
            BEGIN SELECT RAISE(ABORT, 'fixture blocks release'); END
        """)
    with pytest.raises(IntegrityError, match="blocks release"):
        _ = interrupt_unknown_agy_turn(writes, request, verify_isolation=_verify_isolation)
    _assert_original(writes, request)


async def test_concurrent_maintenance_settles_once(tmp_path: Path) -> None:
    writes, request, _ = await _seed(tmp_path)
    other = replace(writes, node=replace(writes.node, commit_gate=Lock()))

    def interrupt(host: HostLocalWrites) -> HostTurnStatus | None:
        try:
            return interrupt_unknown_agy_turn(
                host, request, verify_isolation=_verify_isolation
            ).status
        except ValueError as error:
            assert "latest unresolved" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(interrupt, (writes, other))).count(HostTurnStatus.FAILED) == 1


def test_pre_interruption_owner_turns_migrates_and_upgrades_cleanly(tmp_path: Path) -> None:
    from base.db.sqlite.agent_migration import migrate_agent_db
    from base.db.sqlite.write import read_transaction, write_transaction
    from services.agent_runner.agent_host.invocation.host_turn_store import (
        upgrade_turn_schema_for_interruption,
    )

    db_path = tmp_path / "legacy-pre-interruption.db"
    origin = signed_origin()
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.executescript(
            """
            CREATE TABLE agent_publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_key TEXT NOT NULL UNIQUE,
                runtime_source_key BLOB,
                mode TEXT NOT NULL,
                content TEXT,
                suggestions TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE owner_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inbox_operation_id TEXT NOT NULL UNIQUE,
                principal TEXT NOT NULL,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                payload_json TEXT
            ) STRICT;
            INSERT INTO owner_inbox (id, inbox_operation_id, principal, kind, content)
            VALUES (1, '1111111111111111111111111111111111111111111111111111111111111111', 'operator:c', 'chat', 'hi');
            """
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
        legacy_turns = _LEGACY_TURNS.replace("host_turns", "owner_turns").replace(
            "host_inbox", "owner_inbox"
        )
        _ = conn.execute(legacy_turns)
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.executescript(
            """
            INSERT INTO owner_turns (inbox_id, inbox_operation_id, receipt_digest, generation, status, failure_reason)
            VALUES (
                1,
                '1111111111111111111111111111111111111111111111111111111111111111',
                '2222222222222222222222222222222222222222222222222222222222222222',
                0,
                'reconciliation_required',
                'execution_uncertain'
            );
            CREATE TABLE placement_link (
                generation INTEGER PRIMARY KEY CHECK (generation >= 0),
                digest TEXT NOT NULL,
                owner_node TEXT NOT NULL,
                payload BLOB NOT NULL,
                signature BLOB NOT NULL,
                evidence_digest TEXT NOT NULL
            ) STRICT;
            CREATE TABLE owner_authority (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                cluster_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                generation INTEGER REFERENCES placement_link(generation),
                status TEXT
            ) STRICT;
            """
        )
        _ = conn.execute(
            "INSERT INTO placement_link VALUES (0, ?, 'mini', ?, ?, 'ev')",
            (origin.digest(), origin.signing_bytes(), origin.signature),
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            "INSERT INTO owner_authority VALUES (1, ?, ?, 0, 'active')",
            (CLUSTER, str(AGENT)),
        )

    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        assert migrate_agent_db(conn)
        upgrade_turn_schema_for_interruption(conn)
        upgrade_turn_schema_for_interruption(conn)
        _ = conn.execute(
            "UPDATE host_turns SET status = 'failed', failure_reason = 'interrupted' WHERE inbox_id = 1"
        )

    with read_transaction(db_path, timeout_s=5.0) as conn:
        assert conn.execute("SELECT status, failure_reason FROM host_turns").fetchall() == [
            ("failed", "interrupted")
        ]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("retired_on_restart", [False, True])
async def test_interrupt_unknown_agy_turn_supports_first_turn_crash_without_previous_completed(
    tmp_path: Path, retired_on_restart: bool
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    first = writes.accept(_inbound("first turn crash before completing")).receipt
    writer = uuid5(AGENT, first.inbox_operation_id)

    async def crash_first(turn: HostTurnInput) -> HostTurnResult:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            acquire_provider_writer(conn, writer=writer, generation=0)
        raise RuntimeError("daemon crashed before first turn completed")

    turns = HostTurnExecutor(writes, crash_first, _now, isolate_writer=_writer_survives)
    pending = await turns.run_next(AGENT)
    assert pending is not None and pending.status is HostTurnStatus.RECONCILIATION_REQUIRED
    if retired_on_restart:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            release_provider_writer(conn, writer=writer, generation=0)

    interruption, session_id = prepare_agy_interruption(
        writes,
        AGENT,
        first.inbox_id,
        generation=0,
        operator=f"operator:{CLUSTER}",
        decided_at=_now(),
        session_id=None,
    )
    assert session_id == "unconfirmed"
    assert interruption.writer == writer and interruption.writer_inbox_id == first.inbox_id

    dry = dry_run_unknown_agy_turn(
        writes,
        interruption,
        verify_isolation=lambda item: agy_isolation_digest(
            item.agent,
            item.generation,
            item.writer,
            item.writer_inbox_id,
            item.inbox_id,
            item.operation_id,
        ),
    )
    assert dry.status is HostTurnStatus.RECONCILIATION_REQUIRED

    # If a different writer still holds the lock, validation must fail even when previous is None.
    wrong_writer = interruption.model_copy(
        update={"writer": uuid5(AGENT, "wrong-writer"), "writer_inbox_id": first.inbox_id}
    )
    if not retired_on_restart:
        with pytest.raises(ValueError, match="writer"):
            _ = interrupt_unknown_agy_turn(
                writes, wrong_writer, verify_isolation=lambda item: item.isolation_sha256
            )

    settled = interrupt_unknown_agy_turn(
        writes,
        interruption,
        verify_isolation=lambda item: agy_isolation_digest(
            item.agent,
            item.generation,
            item.writer,
            item.writer_inbox_id,
            item.inbox_id,
            item.operation_id,
        ),
    )
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not provider_writer_pending(conn)


async def _writer_survives(_agent: UUID) -> bool:
    """An old provider writer survives isolation: the one state that quarantines a turn."""
    return False
