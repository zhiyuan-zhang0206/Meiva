import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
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
from services.agent_runner.agent_host.invocation.external.owner_harness import OwnerHarnessAdapter
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnStatus,
    OwnerWorkStep,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _activate(home: Path) -> OwnerLocalWrites:
    (home / str(AGENT)).mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = OwnerLocalNode(home, home / "node.db", log, "mini", False, 2, Lock())
    writes = OwnerLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def _configured(home: Path) -> tuple[OwnerLocalWrites, OwnerHarnessConfig]:
    writes = _activate(home)
    fixture = Path(__file__).parents[1] / "provider/tests/owner_agy_cli.py"
    executable = home / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    (home / "multi-step").touch()
    config = OwnerHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(home)},
        executable,
        home,
        user_delivery_mode="prefix",
    )
    return writes, config


async def test_antigravity_publication_projects_each_sealed_planner_block(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = OwnerTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)

    cases = (
        (f"{HIDE_FROM_USER}\nprivate", f"{DISPLAY_TO_USER}\r\nanswer", "answer"),
        (f"{DISPLAY_TO_USER}\nprogress", f"{HIDE_FROM_USER}\nprivate", "progress"),
        (f"{DISPLAY_TO_USER}\nprogress", "unmarked", "progress"),
        (f"{DISPLAY_TO_USER}\nprogress", f"{DISPLAY_TO_USER}\nanswer", "progress\nanswer"),
        (f"{HIDE_FROM_USER}\nprivate", f" {DISPLAY_TO_USER}  ", None),
        ("unmarked", DISPLAY_TO_USER[:-1], None),
    )
    session_id = None
    for index, (intermediate, terminal, expected) in enumerate(cases):
        _ = (home / "reply-blocks.json").write_text(json.dumps([intermediate, terminal]))
        request = InboundRequest(
            AGENT,
            0,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey(f"input-{index}"),
            "chat",
            "repeated user input",
        )
        receipt = writes.accept(request).receipt
        record = await executor.run_next(AGENT)
        assert record is not None and record.status == OwnerTurnStatus.COMPLETED
        result = record.result
        assert result is not None
        session_id = session_id or result.session_id
        assert result.session_id == session_id
        reopened = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
        work = reopened.read_work_steps(AGENT, result, receipt.inbox_operation_id)
        if expected is None:
            assert result.reply_ref is None and record.publication_id is None
            assert work is None
        else:
            assert result.reply_ref == result.evidence_ref and record.publication_id is not None
            assert await reopened.read_reply(AGENT, result) == expected
            assert work == (
                expected,
                (OwnerWorkStep(id="1", name="Read file", status="completed"),),
            )


async def test_legacy_antigravity_timestamp_requires_a_bound_input(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = OwnerTurnExecutor(
        writes,
        adapter.run_turn,
        clock.now,
        adapter.read_reply,
        resolve_input_timestamp=adapter.read_input_timestamp,
    )
    sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
    request = InboundRequest(AGENT, 0, sender, OperationKey("legacy"), "chat", "fixture input")
    receipt = writes.accept(request).receipt
    (new,) = executor.read_page(AGENT, limit=1)
    assert new.received_at is not None and datetime.fromisoformat(new.received_at).tzinfo == UTC
    replay = writes.accept(request)
    assert not replay.inserted and replay.receipt == receipt
    assert executor.read_page(AGENT, limit=1) == (new,)

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TABLE owner_inbox_received")
    (legacy,) = executor.read_page(AGENT, limit=1)
    assert legacy.received_at is None and legacy.fact.receipt == receipt
    assert not writes.accept(request).inserted
    turn = await executor.run_next(AGENT)
    assert turn is not None and turn.status is OwnerTurnStatus.COMPLETED
    assert await executor.replay_input_timestamp(AGENT, turn) == "2026-12-12T12:00:00Z"
    assert turn.result is not None
    assert adapter.read_input_timestamp(AGENT, turn.result, "different-input") is None
