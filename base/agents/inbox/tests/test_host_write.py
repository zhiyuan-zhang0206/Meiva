from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from base.agents.inbox.host_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    WrongTargetError,
    accept_and_wake,
)
from base.agents.inbox.tests.fake_host_writer import FakeHostInboxWriter, RecordingWake
from base.agents.incarnation.identity import InvalidAgentIdentityError
from base.cluster.authority.generation import UnsupportedGenerationError
from base.cluster.authority.peer_contract.authority import AuthorityStatus

AGENT = "0190a000-0000-7000-8000-00000000f003"


def _writer() -> FakeHostInboxWriter:
    return FakeHostInboxWriter(agent=uuid.UUID(AGENT))


def _request(
    *, key: str = "op-1", content: str = "hello", generation: int = 0, principal: str = "user:u1"
) -> InboundRequest:
    return InboundRequest(
        agent=uuid.UUID(AGENT),
        routed_generation=generation,
        principal=OriginPrincipal(principal),
        operation_key=OperationKey(key),
        kind="chat",
        content=content,
    )


def test_inbound_request_requires_uuidv7() -> None:
    with pytest.raises(InvalidAgentIdentityError, match="UUIDv7"):
        _ = replace(_request(), agent=uuid.UUID("0190a000-0000-4000-8000-00000000f003"))


def test_retry_replays_the_original_receipt_without_a_second_row() -> None:
    writer = _writer()
    first = writer.accept(_request())
    again = writer.accept(_request())
    assert first.inserted and not again.inserted
    assert again.receipt == first.receipt
    assert len(writer.inbox) == 1


def test_same_key_from_another_principal_is_a_separate_operation() -> None:
    writer = _writer()
    _ = writer.accept(_request())
    assert writer.accept(_request(principal="user:u2")).inserted


def test_inbox_operation_identity_uses_authenticated_scope_and_key() -> None:
    receipt = _writer().accept(_request()).receipt
    changed_scope = (
        replace(receipt, agent=uuid.UUID("0190a000-0000-7000-8000-00000000f004")),
        replace(receipt, principal=OriginPrincipal("user:u2")),
        replace(receipt, operation_key=OperationKey("op-2")),
    )
    assert len({r.inbox_operation_id for r in (receipt, *changed_scope)}) == 4
    moved = replace(receipt, generation=2, inbox_id=19)
    assert moved.inbox_operation_id == receipt.inbox_operation_id


def test_key_reuse_with_different_content_is_rejected() -> None:
    writer = _writer()
    _ = writer.accept(_request())
    with pytest.raises(OperationKeyConflictError):
        _ = writer.accept(_request(content="changed"))


def test_lost_response_is_recoverable_after_writer_restart() -> None:
    writer = _writer()
    sent = _request()
    receipt = writer.accept(sent).receipt
    restarted = _writer()
    restarted.receipts = writer.receipts.copy()
    replay = restarted.accept(sent)
    assert replay.receipt == receipt and not replay.inserted
    assert not restarted.inbox


def test_routed_generation_zero_is_the_only_one_accepted() -> None:
    writer = _writer()
    assert writer.accept(_request(generation=0)).inserted
    with pytest.raises(UnsupportedGenerationError):
        _ = writer.accept(_request(key="op-2", generation=1))
    assert len(writer.inbox) == 1


def test_commit_precedes_wake_and_replay_wakes_again() -> None:
    writer = _writer()
    wake = RecordingWake(writer.log)
    _ = accept_and_wake(writer, wake, _request())
    _ = accept_and_wake(writer, wake, _request())
    assert writer.log == ["commit", "wake", "replay", "wake"]


def test_relinquished_source_redirects_even_for_a_stored_receipt() -> None:
    writer = _writer()
    _ = writer.accept(_request())
    writer.status = AuthorityStatus.RELINQUISHED
    with pytest.raises(NotCurrentHostError):
        _ = writer.accept(_request())
    with pytest.raises(NotCurrentHostError):
        _ = writer.accept(_request(key="op-new"))


def test_frozen_agent_accepts_and_replays_nothing() -> None:
    writer = _writer()
    _ = writer.accept(_request())
    writer.status = AuthorityStatus.FROZEN
    with pytest.raises(AgentFrozenError):
        _ = writer.accept(_request())
    with pytest.raises(AgentFrozenError):
        _ = writer.accept(_request(key="op-new"))
    assert len(writer.inbox) == 1


def test_unauthorized_principal_is_rejected_before_receipt_lookup() -> None:
    writer = _writer()
    _ = writer.accept(_request())
    writer.authorized = False
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = writer.accept(_request())


def test_request_for_another_agent_is_rejected() -> None:
    writer = _writer()
    other = InboundRequest(
        agent=uuid.UUID("0190a000-0000-7000-8000-00000000f005"),
        routed_generation=0,
        principal=OriginPrincipal("user:u1"),
        operation_key=OperationKey("op-1"),
        kind="chat",
        content="hello",
    )
    with pytest.raises(WrongTargetError):
        _ = writer.accept(other)
