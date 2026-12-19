"""Three-way causal turn recovery: planned stop, unexpected end, and our own contract error."""

from __future__ import annotations

import subprocess
from asyncio import CancelledError
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import psutil
import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.api_contracts.agent_contract import Harness
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_local
from base.lm.harness import HarnessQuotaExhaustedError
from base.log import logger
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_writer_fence import WriterFence
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.operator_routing.settle_route import (
    settle_unresolved,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_store import (
    read_timeline_facts,
    timeline_entries,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_HANDOFF_KIND,
    HostTurnContractError,
    HostTurnFailure,
    HostTurnInput,
    HostTurnInterruptedError,
    HostTurnOutcomeUnknownError,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _timeline_page(turns: HostTurnExecutor, *, limit: int, descending: bool = False):
    with turns.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = read_timeline_facts(
            conn,
            AGENT,
            cursor=None,
            descending=descending,
            limit=limit,
        )
        return timeline_entries(conn, facts, may_replay_work=False)


def _now() -> datetime:
    return datetime(2026, 12, 17, tzinfo=UTC)


def _host(path: Path) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _accept(writes: HostLocalWrites, text: str) -> int:
    request = InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
    )
    return writes.accept(request).receipt.inbox_id


def _result(text: str) -> HostTurnResult:
    return HostTurnResult(
        harness="claude_code",
        session_id="recovery-session",
        provider_turn_id=text,
        evidence_ref=f"evidence-{text}",
    )


async def _crash(_turn: HostTurnInput) -> HostTurnResult:
    raise CancelledError


async def _completes(_turn: HostTurnInput) -> HostTurnResult:
    return _result("next")


async def test_unknown_provider_outcome_settles_from_the_record(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    lost, proved, queued = (_accept(writes, text) for text in ("lost", "proved", "queued"))
    isolated: list[UUID] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt.inbox_id == queued:
            return _result("queued")
        raise HostTurnOutcomeUnknownError("provider process isolation unconfirmed")

    async def isolate(agent: UUID) -> bool:
        isolated.append(agent)
        return True

    def prove(_agent: UUID, _previous: HostTurnResult | None, key: str) -> HostTurnResult | None:
        record = turns.read(AGENT, proved)
        return _result("proved") if record and record.inbox_operation_id == key else None

    turns = HostTurnExecutor(writes, execute, _now, isolate_writer=isolate, prove_completion=prove)
    first = await turns.run_next(AGENT)
    assert first is not None and first.inbox_id == lost
    assert (first.status, first.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.INTERRUPTED,
    )
    second = await turns.run_next(AGENT)
    assert second is not None and second.inbox_id == proved
    assert second.status is HostTurnStatus.COMPLETED and second.result == _result("proved")
    third = await turns.run_next(AGENT)
    assert third is not None and third.inbox_id == queued
    assert third.status is HostTurnStatus.COMPLETED and isolated == [AGENT, AGENT]


async def test_our_contract_error_settles_the_turn_with_an_alert_and_never_parks_the_inbox(
    tmp_path: Path,
) -> None:
    writes = _host(tmp_path.resolve())
    broken, crashed, queued = (_accept(writes, text) for text in ("broken", "crashed", "queued"))
    isolated: list[UUID] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt.inbox_id == queued:
            return _result("queued")
        if turn.inbound.receipt.inbox_id == crashed:
            raise ValueError("an unexpected host bug")
        raise HostTurnContractError("Provider completion is unverifiable: parser bug")

    async def isolate(agent: UUID) -> bool:
        isolated.append(agent)
        return True

    turns = HostTurnExecutor(writes, execute, _now, isolate_writer=isolate)
    alerts: list[str] = []
    sink = logger.add(lambda message: alerts.append(str(message)), level="ERROR")
    try:
        unread = await turns.run_next(AGENT)
        failed = await turns.run_next(AGENT)
    finally:
        logger.remove(sink)
    for settled, inbox_id in ((unread, broken), (failed, crashed)):
        assert settled is not None and settled.inbox_id == inbox_id
        assert (settled.status, settled.failure_reason) == (
            HostTurnStatus.FAILED,
            HostTurnFailure.INTERRUPTED,
        )
    assert isolated == [AGENT], "only the unexpected error isolates the writer first"
    assert sum("ALERT" in alert and "could not read" in alert for alert in alerts) == 2
    following = await turns.run_next(AGENT)
    assert following is not None and following.inbox_id == queued
    assert following.status is HostTurnStatus.COMPLETED


async def test_an_unexpected_error_quarantines_only_when_the_writer_survives(
    tmp_path: Path,
) -> None:
    writes = _host(tmp_path.resolve())
    crashed = _accept(writes, "crashed")

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise ValueError("an unexpected host bug")

    async def survives(_agent: UUID) -> bool:
        return False

    turns = HostTurnExecutor(writes, execute, _now, isolate_writer=survives)
    parked = await turns.run_next(AGENT)
    assert parked is not None and parked.inbox_id == crashed
    assert parked.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert parked.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    settled = settle_unresolved(turns, AGENT, crashed)
    assert settled.status is HostTurnStatus.FAILED


def _admit_native(writes: HostLocalWrites, inbox_id: int) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("""
            CREATE TABLE host_native_admissions (
                inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
                agent_id INTEGER NOT NULL, runtime_generation TEXT NOT NULL,
                runtime_host TEXT NOT NULL, lease_id TEXT NOT NULL UNIQUE,
                turn INTEGER NOT NULL, claimed_at TEXT NOT NULL
            ) STRICT
            """)
        _ = conn.execute(
            "INSERT INTO host_native_admissions VALUES (?, 7, ?, ?, ?, 1, ?)",
            (inbox_id, "a" * 32, "b" * 32, "c" * 32, _now().isoformat()),
        )


async def test_startup_interrupts_a_native_admission_and_frees_the_inbox(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    admitted, queued = _accept(writes, "native"), _accept(writes, "queued")

    async def admit_and_crash(turn: HostTurnInput) -> HostTurnResult:
        _admit_native(writes, turn.inbound.receipt.inbox_id)
        raise CancelledError

    with pytest.raises(CancelledError):
        _ = await HostTurnExecutor(writes, admit_and_crash, _now).run_next(AGENT)
    turns = HostTurnExecutor(writes, _completes, _now, isolate_startup_writer=lambda _: True)
    settled = turns.recover_startup(AGENT)
    assert settled is not None and settled.inbox_id == admitted
    assert (settled.status, settled.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.INTERRUPTED,
    )
    following = await turns.run_next(AGENT)
    assert following is not None and following.inbox_id == queued


async def test_startup_quarantines_when_the_old_writer_survives(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    running, _queued = _accept(writes, "running"), _accept(writes, "queued")
    with pytest.raises(CancelledError):
        _ = await HostTurnExecutor(writes, _crash, _now).run_next(AGENT)
    turns = HostTurnExecutor(writes, _completes, _now, isolate_startup_writer=lambda _: False)
    parked = turns.recover_startup(AGENT)
    assert parked is not None and parked.inbox_id == running
    assert parked.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert parked.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    assert await turns.run_next(AGENT) is None


@pytest.mark.parametrize("harness", [Harness.CODEX, Harness.ANTIGRAVITY])
async def test_startup_settles_codex_and_antigravity_turns_without_a_record(
    tmp_path: Path, harness: Harness
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    running, queued = _accept(writes, "running"), _accept(writes, "queued")
    with pytest.raises(CancelledError):
        _ = await HostTurnExecutor(writes, _crash, _now).run_next(AGENT)
    provider, workspace = home / "provider", home / "workspace"
    provider.mkdir()
    workspace.mkdir()
    config = HostHarnessConfig(
        harness, workspace, {"HOME": str(home)}, home / "never-launch", provider
    )
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=system_clock())
    turns = HostTurnExecutor(
        writes,
        _completes,
        _now,
        isolate_startup_writer=adapter.isolate_startup_writer,
        prove_completion=adapter.prove_startup_completion,
    )
    settled = turns.recover_startup(AGENT)
    assert settled is not None and settled.inbox_id == running
    assert (settled.status, settled.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.INTERRUPTED,
    )
    following = await turns.run_next(AGENT)
    assert following is not None and following.inbox_id == queued


def test_writer_fence_reaps_a_surviving_provider_process(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    fence = WriterFence(writes)
    survivor = subprocess.Popen(["/bin/sleep", "60"])
    try:
        fence.record(AGENT, survivor.pid)
        assert fence.isolate(AGENT) is True
        assert survivor.wait(timeout=10) is not None
        assert not psutil.pid_exists(survivor.pid) or survivor.poll() is not None
        assert fence.isolate(AGENT) is True
    finally:
        survivor.kill()
        _ = survivor.wait()


def test_writer_fence_reports_a_survivor_and_keeps_its_record(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    survivor = subprocess.Popen(["/bin/sleep", "60"])
    try:
        fence = WriterFence(writes, reap=tuple)
        fence.record(AGENT, survivor.pid)
        assert fence.isolate(AGENT) is False
        assert fence.isolate(AGENT) is False
        assert WriterFence(writes).isolate(AGENT) is True
    finally:
        survivor.kill()
        _ = survivor.wait()


@pytest.mark.parametrize("replay", [True, False])
async def test_quota_fault_keeps_the_failed_attempt_and_retries_before_queued_chat(
    tmp_path: Path,
    replay: bool,
) -> None:
    writes = _host(tmp_path.resolve())
    original = _accept(writes, "original")
    queued = _accept(writes, "already queued")
    later = _accept(writes, "queued later")
    calls: list[tuple[str, str | None, str]] = []
    notes: list[str | None] = []

    async def execute(request: HostTurnInput) -> HostTurnResult:
        previous = None if request.previous is None else request.previous.provider_turn_id
        key = request.inbound.receipt.inbox_operation_id
        calls.append((request.inbound.content, previous, key))
        notes.append(None if request.handoff is None else request.handoff.content)
        if request.inbound.receipt.inbox_id == original:
            raise HarnessQuotaExhaustedError("Account window exhausted", replayable=True)
        return _result(request.inbound.content)

    handoff: tuple[int | None, bool] = (None, False)
    turns = HostTurnExecutor(
        writes, execute, _now, quota_retry=lambda _: replay, active_handoff=lambda _: handoff
    )
    faulted = await turns.run_next(AGENT)
    assert faulted is not None and faulted.status is HostTurnStatus.FAILED
    assert faulted.failure_detail == "Quota exhausted: Account window exhausted"
    if replay:
        note = writes.accept(
            InboundRequest(
                AGENT,
                OriginPrincipal("system"),
                OperationKey("handoff"),
                HARNESS_HANDOFF_KIND,
                "Previous harness reached its quota",
            )
        )
        handoff = (note.receipt.inbox_id, False)
        repeated = await turns.run_next(AGENT)
        assert repeated is not None and repeated.inbox_id > later
        assert calls[0][0] == calls[1][0] and calls[0][2] != calls[1][2]
        assert turns.read(AGENT, original) == faulted
        assert notes == [None, "Previous harness reached its quota"]
    second = await turns.run_next(AGENT)
    assert notes[-1] is None
    assert second is not None and second.inbox_id == queued
    assert calls[-1][:2] == ("already queued", "original" if replay else None)
    third = await turns.run_next(AGENT)
    assert third is not None and third.inbox_id == later
    assert calls[-1][:2] == ("queued later", "already queued")
    assert await turns.run_next(AGENT) is None


@pytest.mark.parametrize(
    "path", ["normal", "live_recovery", "native_checkpoint", "interrupted", "unverifiable"]
)
async def test_handoff_delivery_is_recorded_during_live_settlement(
    tmp_path: Path, path: str
) -> None:
    writes = _host(tmp_path.resolve())
    first, next_input = (_accept(writes, text) for text in ("first", "next"))
    handoff = _handoff_note(writes)
    prompts: list[str | None] = []
    result = _result("first")
    if path == "native_checkpoint":
        result = result.model_copy(update={"harness": "meiva"})

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        prompts.append(None if turn.handoff is None else turn.handoff.content)
        if turn.inbound.receipt.inbox_id == next_input:
            return _result("next")
        if path == "interrupted":
            raise HostTurnInterruptedError("Provider stopped after submitting the first input")
        if path == "unverifiable":
            raise HostTurnContractError("Provider completed but the local result is unverifiable")
        if path == "live_recovery":
            raise HostTurnOutcomeUnknownError("Provider wrote the result before disconnecting")
        if path == "native_checkpoint":
            with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
                turns.commit_native_checkpoint(conn, turn, result)
        return result

    turns = HostTurnExecutor(
        writes,
        execute,
        _now,
        active_handoff=lambda _: (handoff, False),
        prove_completion=lambda _agent, _previous, _key: result,
    )
    settled = await turns.run_next(AGENT)
    assert settled is not None and settled.inbox_id == first
    _assert_handoff_settlement(
        settled, handoff, interrupted=path in ("interrupted", "unverifiable")
    )
    assert await turns.run_next(AGENT) is not None
    assert prompts == ["Letter for the successor", None]
    assert _timeline_page(turns, descending=True, limit=3)[0].fact.receipt.inbox_id == handoff
    assert [entry.fact.receipt.inbox_id for entry in _timeline_page(turns, limit=4)] == [
        first,
        next_input,
        handoff,
    ]
    assert await turns.run_next(AGENT) is None


@pytest.mark.parametrize(
    ("path", "failure"),
    [
        ("startup_proven", None),
        ("startup_unproven", HostTurnFailure.INTERRUPTED),
        ("reconciled", None),
        ("operator_interrupted", HostTurnFailure.INTERRUPTED),
        ("not_submitted", HostTurnFailure.NOT_SUBMITTED),
    ],
)
async def test_handoff_delivery_after_daemon_restart(
    tmp_path: Path, path: str, failure: HostTurnFailure | None
) -> None:
    writes = _host(tmp_path.resolve())
    first, next_input = (_accept(writes, text) for text in ("first", "next"))
    handoff = _handoff_note(writes)
    prompts: list[str | None] = []

    async def crash(turn: HostTurnInput) -> HostTurnResult:
        assert turn.handoff is not None
        assert turn.handoff.content == "Letter for the successor"
        return await _crash(turn)

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        prompts.append(None if turn.handoff is None else turn.handoff.content)
        return _result("next")

    def active_handoff(_agent: UUID) -> tuple[int, bool]:
        return handoff, False

    crashed = HostTurnExecutor(writes, crash, _now, active_handoff=active_handoff)
    with pytest.raises(CancelledError):
        _ = await crashed.run_next(AGENT)

    turns = HostTurnExecutor(writes, execute, _now, active_handoff=active_handoff)
    settled = _settle_crashed_handoff(turns, first, path)
    assert settled is not None
    assert turns.read(AGENT, first) == settled
    assert settled.failure_reason is failure
    if failure is None:
        _assert_handoff_settlement(settled, handoff, interrupted=False)
    following = await turns.run_next(AGENT)
    assert following is not None
    assert following.inbox_id == next_input
    assert prompts == ["Letter for the successor" if failure else None]
    assert following.result is not None
    assert following.result.handoff_inbox_id == (handoff if failure else None)


def _settle_crashed_handoff(
    turns: HostTurnExecutor, inbox_id: int, path: str
) -> HostTurnRecord | None:
    if path == "startup_unproven":
        return turns.recover_startup(AGENT)
    if path == "startup_proven":
        return turns.recover_startup(
            AGENT, prove_completion=lambda _agent, _previous, _key: _result("first")
        )
    assert turns.recover(AGENT) is not None
    if path == "operator_interrupted":
        return settle_unresolved(turns, AGENT, inbox_id)
    proof = HostTurnFailure.NOT_SUBMITTED if path == "not_submitted" else _result("first")
    return turns.reconcile(AGENT, inbox_id, proven_outcome=proof)


def _handoff_note(writes: HostLocalWrites) -> int:
    request = InboundRequest(
        AGENT,
        OriginPrincipal("system"),
        OperationKey("letter"),
        HARNESS_HANDOFF_KIND,
        "Letter for the successor",
    )
    return writes.accept(request).receipt.inbox_id


def _assert_handoff_settlement(settled: HostTurnRecord, handoff: int, *, interrupted: bool) -> None:
    if interrupted:
        assert settled.failure_reason is HostTurnFailure.INTERRUPTED
        assert settled.result is None
    else:
        assert settled.status is HostTurnStatus.COMPLETED
        assert settled.result is not None and settled.result.handoff_inbox_id == handoff


async def test_ordinary_turn_persists_no_skill_or_visibility_metadata(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    sent = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("operator:fixture"),
            OperationKey(f"{NODE_SEND_OPERATION_PREFIX}0190a000-0000-44dc-8dae-a7cc4ecd6397"),
            "chat",
            "A human input",
        )
    ).receipt

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        return _result("ordinary").model_copy(
            update={"recommended_skills": ("offered-skill",), "invalid_visibility": True}
        )

    turns = HostTurnExecutor(writes, execute, _now)
    settled = await turns.run_next(AGENT)
    assert settled is not None and settled.result == _result("ordinary")
    assert turns.read(AGENT, sent.inbox_id) == settled
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT result_json FROM host_turns WHERE inbox_id = ?", (sent.inbox_id,)
        ).fetchone() == (_result("ordinary").model_dump_json(),)
        assert conn.execute(
            "SELECT content FROM host_inbox WHERE id > ?", (sent.inbox_id,)
        ).fetchall() == [(REPLY_VISIBILITY_RESEND,)]
