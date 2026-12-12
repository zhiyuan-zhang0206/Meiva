from __future__ import annotations

import pytest

from base.agents.inbox.owner_write import (
    AgentUuid,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    OwnerSupersededError,
    StaleOwnerRouteError,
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
        agent=AgentUuid(AGENT),
        owner_generation=generation,
        principal=OriginPrincipal(principal),
        operation_key=OperationKey(key),
        kind="chat",
        content=content,
    )


@pytest.mark.parametrize(
    "value",
    [
        "not-a-uuid",
        "5d5e1a6e-1b6e-4c7e-8e0e-0a1b2c3d4e5f",
        AGENT.upper(),
    ],
)
def test_agent_identity_must_be_canonical_uuid7(value: str) -> None:
    with pytest.raises(ValueError):
        AgentUuid(value)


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
        writer.accept(_request(content="changed"))


def test_lost_response_is_recoverable_by_lookup() -> None:
    writer = FakeOwnerInboxWriter()
    sent = _request()
    receipt = writer.accept(sent).receipt
    assert writer.lookup(sent.principal, sent.operation_key) == receipt


def test_stale_route_is_rejected_and_newer_proof_supersedes_owner() -> None:
    writer = FakeOwnerInboxWriter(generation=2)
    with pytest.raises(StaleOwnerRouteError):
        writer.accept(_request(generation=1))
    with pytest.raises(OwnerSupersededError):
        writer.accept(_request(generation=3))
    assert not writer.inbox


def test_owner_below_the_proven_generation_does_not_replay() -> None:
    writer = FakeOwnerInboxWriter(generation=1)
    _ = writer.accept(_request(generation=1))
    writer.generation = 0
    with pytest.raises(OwnerSupersededError):
        writer.accept(_request(generation=1))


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
