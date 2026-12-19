"""Owner models accept the shared web wire fixture consumed by the browser tests."""

import json
from pathlib import Path

from pydantic import BaseModel

from base.agents.questions.model import OpenQuestionsFeed, QuestionsChanged
from base.agents.to_user.models import WorkspaceDocumentResponse
from base.agents.upload_delivery.host_attachments import AttachmentWindow
from base.api_contracts.web.receipts import (
    AttachedSendReceipt,
    CancelTurnReceipt,
    ChatViewReceipt,
    SendReceipt,
)

_FIXTURE = Path("base/api_contracts/tests/fixtures/web_wire_cases.json")


def _cases() -> dict[str, object]:
    return json.loads(_FIXTURE.read_text())


def _validate[Model: BaseModel](model: type[Model], raw: object) -> Model:
    return model.model_validate_json(json.dumps(raw))


def test_owner_models_validate_the_shared_web_wire_cases() -> None:
    cases = _cases()
    assert _validate(OpenQuestionsFeed, cases["open_questions_feed"]).open[0].id == 1
    assert _validate(QuestionsChanged, cases["questions_changed"]).code == "questions_changed"
    assert _validate(SendReceipt, cases["send_receipt"]).inserted is True
    assert _validate(AttachedSendReceipt, cases["attached_send_receipt"]).attachment_payload
    assert _validate(CancelTurnReceipt, cases["cancel_turn_receipt"]).cancel_requested is True
    assert _validate(ChatViewReceipt, cases["chat_view_receipt"]).chat_view.seen_seq == "0"
    assert _validate(WorkspaceDocumentResponse, cases["workspace_document"]).content is None
    assert _validate(AttachmentWindow, cases["attachment_window"]).data == "AA=="
