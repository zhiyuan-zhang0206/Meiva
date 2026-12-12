from __future__ import annotations

import uuid

import pytest

from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    WriteConnectionRejectedError,
    accept_and_wake,
    verify_sqlite_version,
    verify_write_connection,
)
from base.agents.inbox.tests.fake_owner_writer import FakeOwnerInboxWriter, RecordingWake

AGENT = "01939f3e-7c1a-7d4b-8a52-3f1c9e0b6a11"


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


def test_retry_replays_the_original_receipt_without_a_second_row() -> None:
    writer = FakeOwnerInboxWriter()
    first = writer.accept(_request())
    again = writer.accept(_request())
    assert first.inserted and not again.inserted
    assert again.receipt == first.receipt
    assert len(writer.inbox) == 1


def test_same_key_from_another_principal_is_a_separate_operation() -> None:
    writer = FakeOwnerInboxWriter()
    _ = writer.accept(_request())
    assert writer.accept(_request(principal="user:u2")).inserted


def test_key_reuse_with_different_content_is_rejected() -> None:
    writer = FakeOwnerInboxWriter()
    _ = writer.accept(_request())
    with pytest.raises(OperationKeyConflictError):
        _ = writer.accept(_request(content="changed"))


def test_lost_response_is_recoverable_by_lookup() -> None:
    writer = FakeOwnerInboxWriter()
    sent = _request()
    receipt = writer.accept(sent).receipt
    assert writer.lookup(sent.principal, sent.operation_key) == receipt


def test_stale_and_unproven_future_routes_are_rejected_without_a_write() -> None:
    writer = FakeOwnerInboxWriter(generation=2)
    with pytest.raises(StaleOwnerRouteError):
        _ = writer.accept(_request(generation=1))
    with pytest.raises(UnprovenFutureRouteError):
        _ = writer.accept(_request(generation=3))
    assert not writer.inbox and writer.generation == 2


def test_current_generation_is_accepted() -> None:
    writer = FakeOwnerInboxWriter(generation=2)
    assert writer.accept(_request(generation=2)).inserted


def test_only_a_verified_placement_fact_raises_the_generation() -> None:
    writer = FakeOwnerInboxWriter(generation=2)
    with pytest.raises(UnprovenFutureRouteError):
        _ = writer.accept(_request(generation=3))
    writer.generation = 3
    assert writer.accept(_request(generation=3)).inserted
    with pytest.raises(StaleOwnerRouteError):
        _ = writer.accept(_request(key="op-2", generation=2))


def test_replay_survives_an_owner_generation_bump() -> None:
    writer = FakeOwnerInboxWriter(generation=0)
    first = writer.accept(_request(generation=0))
    writer.generation = 1
    again = writer.accept(_request(generation=0))
    assert again.receipt == first.receipt and not again.inserted


def test_commit_precedes_wake_and_replay_wakes_again() -> None:
    writer = FakeOwnerInboxWriter()
    wake = RecordingWake(writer.log)
    _ = accept_and_wake(writer, wake, _request())
    _ = accept_and_wake(writer, wake, _request())
    assert writer.log == ["commit", "wake", "replay", "wake"]


def test_sqlite_version_floor() -> None:
    verify_sqlite_version((3, 51, 3))
    verify_sqlite_version((3, 55, 0))
    with pytest.raises(WriteConnectionRejectedError):
        verify_sqlite_version((3, 50, 4))


def test_write_connection_readback_is_enforced_per_platform() -> None:
    linux = {"journal_mode": "wal", "synchronous": 2}
    verify_write_connection(linux, darwin=False)
    with pytest.raises(WriteConnectionRejectedError):
        verify_write_connection(linux, darwin=True)
    verify_write_connection({**linux, "fullfsync": 1, "checkpoint_fullfsync": 1}, darwin=True)
    with pytest.raises(WriteConnectionRejectedError):
        verify_write_connection({"journal_mode": "delete", "synchronous": 2}, darwin=False)
    with pytest.raises(WriteConnectionRejectedError):
        verify_write_connection({"journal_mode": "wal", "synchronous": 1}, darwin=False)
