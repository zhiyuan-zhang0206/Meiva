from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.identity import InvalidAgentIdentityError
from meiva_meta_harness.domain.inbox.host_write import (
    EmptyMessageError,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    WrongTargetError,
)
from meiva_meta_harness.domain.inbox.tests.fake_host_writer import FakeHostInboxWriter

AGENT = "0190a000-0000-7000-8000-00000000f003"


def _writer() -> FakeHostInboxWriter:
    return FakeHostInboxWriter(agent=uuid.UUID(AGENT))


def _request(
    *,
    key: str = "op-1",
    content: str = "hello",
    principal: str = "user:u1",
    delivery: InboxDelivery | str = InboxDelivery.STEER,
) -> InboundRequest:
    return InboundRequest(
        agent=uuid.UUID(AGENT),
        principal=OriginPrincipal(principal),
        operation_key=OperationKey(key),
        kind=InboxKind.USER,
        content=content,
        delivery=InboxDelivery(delivery),
    )


def test_inbound_request_requires_uuidv7() -> None:
    with pytest.raises(InvalidAgentIdentityError, match="UUIDv7"):
        _ = replace(_request(), agent=uuid.UUID("0190a000-0000-4000-8000-00000000f003"))


def test_inbound_request_rejects_an_image_without_its_upload_reference() -> None:
    with pytest.raises(ValueError, match="batch_id"):
        _ = replace(
            _request(),
            payload_json='{"image_uploads":[{"name":"image.png","size":1,"content_type":"image/png","ordinal":0}]}',
        )


@pytest.mark.parametrize("content", ["", " \n\t"])
@pytest.mark.parametrize("payload", [None, "{}", '{"attachments":[]}'])
def test_a_message_without_text_or_files_is_refused_with_the_reason(
    content: str, payload: str | None
) -> None:
    with pytest.raises(EmptyMessageError, match="needs text or an attached file"):
        _ = replace(_request(), content=content, payload_json=payload)


def test_a_message_of_files_alone_is_accepted() -> None:
    request = replace(_request(), content="", payload_json='{"attachments":[{"name":"a.txt"}]}')
    assert _writer().accept(request).inserted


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
    moved = replace(receipt, inbox_id=19)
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
        principal=OriginPrincipal("user:u1"),
        operation_key=OperationKey("op-1"),
        kind=InboxKind.USER,
        content="hello",
    )
    with pytest.raises(WrongTargetError):
        _ = writer.accept(other)


def test_delivery_defaults_to_steer_and_accepts_queue() -> None:
    request = InboundRequest(
        agent=uuid.UUID(AGENT),
        principal=OriginPrincipal("user:u1"),
        operation_key=OperationKey("op-1"),
        kind=InboxKind.USER,
        content="hello",
    )
    assert request.delivery is InboxDelivery.STEER
    assert _request(delivery="queue").delivery is InboxDelivery.QUEUE


def test_unknown_delivery_is_rejected() -> None:
    with pytest.raises(ValueError):
        _ = InboxDelivery("later")
