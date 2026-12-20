from __future__ import annotations

import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from meiva_meta_harness.domain.upload_delivery.browser_submission import InboxSubmission


def test_inbox_submission_accepts_optional_or_explicit_delivery() -> None:
    default = InboxSubmission.model_validate_json('{"operation_key":"k1","content":"hello"}')
    assert default.delivery is None
    assert "delivery" not in default.model_dump(mode="json", exclude_none=True)
    queued = InboxSubmission.model_validate_json(
        '{"operation_key":"k2","content":"hello","delivery":"queue"}'
    )
    assert queued.delivery is InboxDelivery.QUEUE
    assert queued.model_dump(mode="json")["delivery"] == "queue"


def test_inbox_submission_rejects_an_unknown_delivery() -> None:
    with pytest.raises(ValidationError):
        _ = InboxSubmission.model_validate_json(
            '{"operation_key":"k3","content":"hello","delivery":"later"}'
        )


def test_attachment_ids_follow_the_host_attachment_contract() -> None:
    attachment = "00000000-0000-4000-9000-00000000f019"
    raw = {"operation_key": "k4", "content": "", "attachment_ids": [attachment]}
    submission = InboxSubmission.model_validate(raw)
    assert submission.model_dump(mode="json")["attachment_ids"] == [attachment]
    with pytest.raises(ValidationError):
        _ = InboxSubmission.model_validate({**raw, "attachment_ids": [attachment] * 17})
    with pytest.raises(ValidationError):
        _ = InboxSubmission.model_validate({**raw, "attachment_ids": ["invalid"]})
