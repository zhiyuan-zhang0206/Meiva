from __future__ import annotations

import json
from asyncio import CancelledError
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid5

import pytest

from base.agents.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.messages.reply_intent import DISPLAY_TO_USER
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
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_HANDOFF_KIND,
    HostTurnFailure,
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig

_SESSION = "00000000-0000-4000-b000-00000000f028"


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
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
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


async def test_startup_recovery_settles_interrupted_and_proved_claude_turns(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    first = writes.accept(_inbound("Interrupted before completion")).receipt
    second = writes.accept(_inbound("Completed on disk before restart")).receipt
    third = writes.accept(_inbound("Queued after restart")).receipt
    handoff = InboundRequest(
        AGENT,
        OriginPrincipal("system"),
        OperationKey("switch"),
        HARNESS_HANDOFF_KIND,
        "A predecessor letter",
    )
    provider, workspace = home / "claude", home / "workspace"
    fresh_session = key_uuid(f"host-session:{first.inbox_operation_id}")
    provider.mkdir(parents=True)
    workspace.mkdir(parents=True)

    async def crash_mid_turn(_turn: HostTurnInput) -> HostTurnResult:
        raise CancelledError

    earlier = HostTurnExecutor(writes, crash_mid_turn, _now)
    with pytest.raises(CancelledError):
        _ = await earlier.run_next(AGENT)

    config = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(home)},
        home / "never-launch",
        provider,
    )
    observed: list[HostTurnStatus] = []
    reopened = _host(home)
    adapter = HostHarnessAdapter({AGENT: config}, reopened, clock=system_clock())

    async def complete_turn(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt == second:
            assert turn.handoff is not None and turn.handoff.content == handoff.content
            record_path = project_record_path(provider, workspace, _SESSION)
            record_path.parent.mkdir(parents=True, exist_ok=True)
            _append_claude_closed_turn(
                record_path, second, parent=None, side="web", text="Proved startup reply"
            )
            raise CancelledError
        assert turn.inbound.receipt == third and turn.previous is not None
        assert turn.previous.session_id == _SESSION and turn.handoff is None
        return HostTurnResult(
            harness="claude_code",
            session_id=_SESSION,
            provider_turn_id="final-turn",
            evidence_ref="final-ev",
        )

    assert fresh_session != _SESSION
    active_id: int | None = None
    turns = HostTurnExecutor(
        reopened,
        complete_turn,
        _now,
        adapter.read_reply,
        observe_activity=lambda _agent, record: observed.append(record.status),
        active_handoff=lambda _: (active_id, False),
    )
    # 1. Interrupted turn with no completed record settles cleanly as FAILED/INTERRUPTED.
    settled = turns.recover_startup(AGENT, prove_completion=adapter.prove_startup_completion)
    assert settled is not None
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    assert HostTurnStatus.RECONCILIATION_REQUIRED not in observed

    # 2. Second turn writes sealed Claude record and crashes before settlement;
    #    startup recovery proves and completes it via explicit previous or deterministic session.
    active_id = reopened.accept(handoff).receipt.inbox_id
    with pytest.raises(CancelledError):
        _ = await turns.run_next(AGENT)
    proved = turns.recover_startup(
        AGENT,
        prove_completion=lambda agent, _prev, key: adapter.prove_reconciliation(
            agent, _SESSION, None, key
        ),
    )
    assert proved is not None and proved.status is HostTurnStatus.COMPLETED
    assert proved.result is not None and proved.result.handoff_inbox_id == active_id
    assert await turns.read_reply(AGENT, second.inbox_id) == "Proved startup reply"

    # 3. Third turn proceeds immediately without manual reconciliation.
    final = await turns.run_next(AGENT)
    assert final is not None and final.inbox_id == third.inbox_id
    assert final.status is HostTurnStatus.COMPLETED


async def test_startup_recovery_ignores_execution_uncertain_and_clears_legacy_daemon_restart(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    legacy = writes.accept(_inbound("Legacy daemon restart")).receipt

    async def crash(_turn: HostTurnInput) -> HostTurnResult:
        raise CancelledError

    earlier = HostTurnExecutor(writes, crash, _now)
    with pytest.raises(CancelledError):
        _ = await earlier.run_next(AGENT)
    assert (fenced := earlier.recover(AGENT)) is not None
    assert fenced.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert fenced.failure_reason is HostTurnFailure.DAEMON_RESTART

    turns = HostTurnExecutor(writes, crash, _now)
    settled = turns.recover_startup(AGENT)
    assert settled is not None and settled.inbox_id == legacy.inbox_id
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED

    uncertain_receipt = writes.accept(_inbound("Explicit uncertain failure")).receipt

    async def fail_uncertain(_turn: HostTurnInput) -> HostTurnResult:
        raise RuntimeError("lost connection")

    turns_uncertain = HostTurnExecutor(
        writes, fail_uncertain, _now, isolate_writer=_writer_survives
    )
    uncertain = await turns_uncertain.run_next(AGENT)
    assert uncertain is not None and uncertain.inbox_id == uncertain_receipt.inbox_id
    assert uncertain.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert uncertain.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    assert turns_uncertain.recover_startup(AGENT) is None


async def _writer_survives(_agent: UUID) -> bool:
    """An old provider writer survives isolation: the one state that quarantines a turn."""
    return False
