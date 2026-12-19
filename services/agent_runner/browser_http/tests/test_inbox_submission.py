from __future__ import annotations

import pytest
from pydantic import ValidationError

from base.api_contracts.inbox_delivery import InboxDelivery
from services.agent_runner.browser_http.app import InboxSubmission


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
