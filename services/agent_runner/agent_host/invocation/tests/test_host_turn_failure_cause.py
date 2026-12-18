"""A turn that did not complete keeps what ended it, and its failure class derives from that."""

import asyncio
from asyncio import CancelledError
from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.status import HostTurnFailureClass, turn_failure_class
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailureCause,
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnOutcomeUnknownError,
    HostTurnRecord,
    HostTurnResult,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def fixed_now() -> datetime:
    return datetime(2026, 12, 18, tzinfo=UTC)


def fixture_host(path: Path) -> HostLocalWrites:
    (path / str(AGENT)).mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(path, path / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    return writes


def submit_chat(writes: HostLocalWrites, content: str) -> int:
    key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
    request = InboundRequest(
        AGENT,
        0,
        OriginPrincipal("operator:fixture"),
        OperationKey(f"node-send-v2:{key}"),
        "chat",
        content,
    )
    return writes.accept(request).receipt.inbox_id


def fixed_reply(text: str) -> HostTurnResult:
    return HostTurnResult(
        harness="claude_code", session_id="cause-session", provider_turn_id=text, evidence_ref=text
    )


def _class(turn: HostTurnRecord) -> HostTurnFailureClass:
    return turn_failure_class(
        turn.status,
        turn.failure_reason,
        turn.failure_cause,
        cancel_requested=turn.cancel_requested,
    )


async def _settled(turns: HostTurnExecutor, inbox_id: int) -> HostTurnRecord:
    settled = await turns.run_next(AGENT)
    assert settled is not None and settled.inbox_id == inbox_id
    assert turns.read(AGENT, inbox_id) == settled, "the cause is read back from the journal"
    return settled


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            HostTurnNotSubmittedError("provider authentication failed", cause=None),
            HostTurnFailureClass.NOT_SUBMITTED,
        ),
        (
            HostTurnNotSubmittedError(
                "provider authentication failed", cause=HostTurnFailureCause.AUTH
            ),
            HostTurnFailureClass.AUTH,
        ),
        (
            HostTurnOutcomeUnknownError(
                "provider reported an unsuccessful turn", cause=HostTurnFailureCause.QUOTA
            ),
            HostTurnFailureClass.QUOTA,
        ),
        (
            HostTurnOutcomeUnknownError("provider reported an unsuccessful turn"),
            HostTurnFailureClass.UNATTRIBUTED,
        ),
    ],
)
async def test_a_recognised_provider_error_is_kept_with_the_settled_turn(
    tmp_path: Path, error: Exception, expected: HostTurnFailureClass
) -> None:
    writes = fixture_host(tmp_path)
    inbox = submit_chat(writes, "Hello")

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise error

    settled = await _settled(HostTurnExecutor(writes, execute, fixed_now), inbox)
    assert _class(settled) is expected


def test_a_provider_outcome_cannot_claim_a_host_stop() -> None:
    with pytest.raises(ValueError, match="host stop"):
        _ = HostTurnOutcomeUnknownError("x", cause=HostTurnFailureCause.HOST_STOP)


async def test_a_shutdown_is_a_host_stop_and_an_operator_stop_an_interrupt(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    shut, stopped, after = (submit_chat(writes, text) for text in ("shut", "stopped", "after"))
    started = asyncio.Event()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt.inbox_id == after:
            return fixed_reply("after")
        started.set()
        _ = await asyncio.Event().wait()
        raise AssertionError("unreachable")

    turns = HostTurnExecutor(writes, execute, fixed_now)
    for inbox, stop in (
        (shut, turns.cancel_for_shutdown),
        (stopped, lambda: turns.request_cancel(AGENT, stopped)),
    ):
        started.clear()
        running = asyncio.create_task(turns.run_next(AGENT))
        _ = await started.wait()
        _ = stop()
        settled = await running
        assert settled is not None and settled.inbox_id == inbox
        assert turns.read(AGENT, inbox) == settled
    shut_turn, stopped_turn = turns.read(AGENT, shut), turns.read(AGENT, stopped)
    assert shut_turn is not None and stopped_turn is not None
    assert (shut_turn.failure_cause, _class(shut_turn)) == (
        HostTurnFailureCause.HOST_STOP,
        HostTurnFailureClass.HOST_STOP,
    )
    assert (stopped_turn.failure_cause, _class(stopped_turn)) == (
        None,
        HostTurnFailureClass.INTERRUPTED,
    )
    completed = await turns.run_next(AGENT)
    assert completed is not None and completed.failure_cause is None


async def test_a_turn_a_restart_finds_running_is_a_host_stop(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox = submit_chat(writes, "Crash")

    async def crash(_turn: HostTurnInput) -> HostTurnResult:
        raise CancelledError

    with pytest.raises(CancelledError):
        _ = await HostTurnExecutor(writes, crash, fixed_now).run_next(AGENT)
    turns = HostTurnExecutor(writes, crash, fixed_now, isolate_startup_writer=lambda _: True)
    settled = turns.recover_startup(AGENT)
    assert settled is not None and settled.inbox_id == inbox
    assert turns.read(AGENT, inbox) == settled
    assert _class(settled) is HostTurnFailureClass.HOST_STOP
