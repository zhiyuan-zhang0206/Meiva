from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    WrongTargetError,
    accept_and_wake,
)
from base.agents.inbox.tests.fake_owner_writer import FakeOwnerInboxWriter, RecordingWake
from base.agents.incarnation.identity import InvalidAgentIdentityError
from base.cluster.authority.peer_contract.authority import AuthorityStatus

AGENT = "01939f3e-7c1a-7d4b-8a52-3f1c9e0b6a11"


def _writer(generation: int = 0) -> FakeOwnerInboxWriter:
    return FakeOwnerInboxWriter(agent=uuid.UUID(AGENT), generation=generation)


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
        _ = replace(_request(), agent=uuid.UUID("01939f3e-7c1a-4d4b-8a52-3f1c9e0b6a11"))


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
        replace(receipt, agent=uuid.UUID("01939f3e-7c1a-7d4b-8a52-3f1c9e0b6a12")),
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


def test_stale_and_unproven_future_routes_are_rejected_without_a_write() -> None:
    writer = _writer(generation=2)
    with pytest.raises(StaleOwnerRouteError):
        _ = writer.accept(_request(generation=1))
    with pytest.raises(UnprovenFutureRouteError):
        _ = writer.accept(_request(generation=3))
    assert not writer.inbox and writer.generation == 2


def test_current_generation_is_accepted() -> None:
    writer = _writer(generation=2)
    assert writer.accept(_request(generation=2)).inserted


def test_only_a_verified_placement_fact_raises_the_generation() -> None:
    writer = _writer(generation=2)
    with pytest.raises(UnprovenFutureRouteError):
        _ = writer.accept(_request(generation=3))
    writer.generation = 3
    assert writer.accept(_request(generation=3)).inserted
    with pytest.raises(StaleOwnerRouteError):
        _ = writer.accept(_request(key="op-2", generation=2))


def test_replay_survives_an_owner_generation_bump() -> None:
    writer = _writer(generation=0)
    first = writer.accept(_request(generation=0))
    writer.generation = 1
    again = writer.accept(_request(generation=0))
    assert again.receipt == first.receipt and not again.inserted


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
    with pytest.raises(NotCurrentOwnerError):
        _ = writer.accept(_request())
    with pytest.raises(NotCurrentOwnerError):
        _ = writer.accept(_request(key="op-new"))


def test_new_owner_replays_an_inherited_receipt_from_an_older_route() -> None:
    source = _writer(generation=1)
    first = source.accept(_request(generation=1))
    target = _writer(generation=2)
    target.receipts = dict(source.receipts)
    target.inbox = list(source.inbox)
    again = target.accept(_request(generation=1))
    assert again.receipt == first.receipt and not again.inserted
    with pytest.raises(StaleOwnerRouteError):
        _ = target.accept(_request(key="op-new", generation=1))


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
        agent=uuid.UUID("01939f3e-7c1a-7d4b-8a52-3f1c9e0b6a22"),
        routed_generation=0,
        principal=OriginPrincipal("user:u1"),
        operation_key=OperationKey("op-1"),
        kind="chat",
        content="hello",
    )
    with pytest.raises(WrongTargetError):
        _ = writer.accept(other)
