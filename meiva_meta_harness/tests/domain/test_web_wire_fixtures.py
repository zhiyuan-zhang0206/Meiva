"""Generate and check the shared Python/browser wire examples."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError

from base.agents.to_user.models import (
    FileRoot,
    WorkspaceDirListing,
    WorkspaceDocumentResponse,
    WorkspaceFileResponse,
)
from base.api_contracts.conversation.live_chat import (
    AgentRoster,
    ChatViewState,
    LiveOperations,
    LiveRosterAgent,
)
from base.api_contracts.conversation.open_question import (
    OpenQuestionsFeed,
    PendingQuestion,
    QuestionsChanged,
)
from base.api_contracts.conversation.timeline_v4 import (
    ItemUpsertFrame,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
    TimelinePageV4,
)
from base.api_contracts.harness.values import AttachmentInfo, QuestionType, TextQuestion
from base.api_contracts.host.status import (
    LiveHostUsage,
    LiveSubscriptionBalances,
    NodeStatusSnapshot,
)
from base.api_contracts.web.statistics import AgentCost, AgentInspectStatistics
from meiva_meta_harness.browser_http.contracts.commands import CommandItem, CommandsResponse
from meiva_meta_harness.browser_http.contracts.receipts import (
    AttachedSendReceipt,
    CancelTurnReceipt,
    ChatViewReceipt,
    CompactQueuedReceipt,
    SendReceipt,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleEntry,
    HostSchedulesSnapshot,
    schedule_key,
)
from meiva_meta_harness.domain.to_user.host_workspace import WorkspaceFileChunk
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentDiscarded,
    AttachmentStaged,
    AttachmentWindow,
)

_FIXTURE = Path("base/api_contracts/tests/fixtures/web_wire_cases.json")
_AGENT = UUID("0190a000-0000-7000-8000-000000000001")
_ATTACHMENT = UUID("00000000-0000-4000-9000-00000000f019")
_AT = datetime(2026, 12, 16, tzinfo=UTC)

type Example = tuple[BaseModel, str, object]


def _chat_examples(attachment: AttachmentInfo) -> dict[str, Example]:
    question = PendingQuestion(
        id=1,
        title="Ship it?",
        content=None,
        created_at=_AT,
        question=TextQuestion(type=QuestionType.TEXT),
    )
    roster = LiveRosterAgent(
        agent=_AGENT,
        harness="codex",
        node="node-a",
        capabilities=LiveOperations(submit=True, stop=True, attachments=True, activity=True),
        alias="1",
    )
    item = TimelineItemV4(
        seq="1",
        rev="1",
        item_id="inbox:1",
        kind=TimelineItemKind.USER_MESSAGE,
        status=TimelineItemStatus.COMPLETED,
        source="user",
        payload="Hello",
        created_at="2026-12-21T00:00:00Z",
        inbox_id=1,
        meta=TimelineItemMeta(attachments=(attachment,)),
    )
    return {
        "roster": (AgentRoster(agents=(roster,), unavailable_hosts=()), "agents", {}),
        "timeline": (
            TimelinePageV4(
                head_seq="1",
                head_rev="1",
                items=(item,),
                run_status="idle",
                server_now="2026-12-21T00:00:00Z",
            ),
            "items",
            {},
        ),
        "stream": (
            ItemUpsertFrame(rev="1", item=item),
            "rev",
            1,
        ),
        "open_questions_feed": (OpenQuestionsFeed(open=[question]), "open", {}),
        "questions_changed": (
            QuestionsChanged(code="questions_changed", open=[question]),
            "open",
            {},
        ),
        "commands": (
            CommandsResponse(
                commands=[CommandItem(name="ship", description="Ship", instruction_hint="What?")]
            ),
            "commands",
            {},
        ),
    }


def _receipt_examples(attachment: AttachmentInfo) -> dict[str, Example]:
    sent = SendReceipt(
        agent=_AGENT,
        operation_key="op-1",
        digest="digest",
        inbox_id=1,
        inbox_operation_id="inbox-op-1",
        inserted=True,
    )
    attached = AttachedSendReceipt(
        agent=_AGENT,
        operation_key="op-2",
        digest="digest",
        inbox_id=2,
        inbox_operation_id="inbox-op-2",
        inserted=True,
        attachment_payload=json.dumps({"attachments": [attachment.model_dump(mode="json")]}),
    )
    cancel = CancelTurnReceipt(
        agent=_AGENT,
        turn_id="turn-1",
        cancel_requested=True,
    )
    view = ChatViewReceipt(
        agent=_AGENT,
        chat_view=ChatViewState(
            hidden=False,
            unread=False,
            seen_seq="0",
            manual_unread_revision=None,
            has_open_question=False,
        ),
    )
    return {
        "send_receipt": (sent, "inserted", "true"),
        "attached_send_receipt": (attached, "attachment_payload", {}),
        "cancel_turn_receipt": (cancel, "turn_id", ""),
        "compact_queued_receipt": (
            CompactQueuedReceipt(kind="compact_queued", agent=_AGENT, operation_key="op-3"),
            "kind",
            "completed",
        ),
        "chat_view_receipt": (view, "chat_view", {}),
    }


def _status_examples() -> dict[str, Example]:
    usage = LiveHostUsage(
        unavailable_hosts=(),
        node="node-a",
        as_of=_AT,
        recording_since=_AT,
        window_hours=0,
        activity=None,
        running=0,
    )
    cost = AgentCost(
        cost_usd=0,
        cost_usd_api=0,
        cost_usd_subscription=0,
        unpriced_calls=0,
        unpriced_calls_api=0,
        unpriced_calls_subscription=0,
        llm_calls=0,
        tokens_in=0,
        tokens_out=0,
        tokens_cached=0,
        tokens_reasoning=0,
        cache_hit_pct=None,
    )
    schedule = HostScheduleEntry(
        schedule_key=schedule_key("node-a", "machine", 1),
        host="node-a",
        scope="machine",
        id=1,
        name="Fixture",
        action="script",
        enabled=True,
        status="scheduled",
        trigger_kind="every",
        interval_seconds=60,
        timezone="UTC",
        timeout_seconds=30,
    )
    return {
        "activity": (AgentInspectStatistics(agent_id=1, cost=cost), "cost", {}),
        "status": (
            NodeStatusSnapshot(unavailable_hosts=(), observed_at=_AT, nodes=()),
            "nodes",
            {},
        ),
        "usage": (usage, "window_hours", -1),
        "balances": (
            LiveSubscriptionBalances(unavailable_hosts=(), observed_at=_AT, entries=()),
            "entries",
            {},
        ),
        "schedules": (
            HostSchedulesSnapshot(unavailable_hosts=(), observed_at=_AT, schedules=(schedule,)),
            "schedules",
            {},
        ),
    }


def _file_examples(attachment: AttachmentInfo) -> dict[str, Example]:
    root = FileRoot(kind="workspace", path="", agent_id=None)
    listing = WorkspaceDirListing(path="", root=root, parent=None, entries=[], truncated=False)
    file = WorkspaceFileResponse(
        path="a.txt",
        root=root,
        name="a.txt",
        extension=".txt",
        content="a",
        size=1,
        binary=False,
        modified_at=_AT,
    )
    chunk = WorkspaceFileChunk(
        content_base64="YQ==",
        name="a.txt",
        size=1,
        content_type="text/plain",
        version="fixture",
        next_offset=None,
    )
    window = AttachmentWindow(
        id=attachment.id,
        name=attachment.name,
        size=attachment.size,
        content_type=attachment.content_type,
        data="YQ==",
        next_offset=None,
    )
    return {
        "workspace_document": (
            WorkspaceDocumentResponse(content=None, modified_at=None),
            "content",
            {},
        ),
        "workspace_listing": (listing, "entries", {}),
        "workspace_file": (file, "root", {}),
        "workspace_chunk": (chunk, "content_base64", {}),
        "attachment_info": (attachment, "size", 0),
        "attachment_window": (window, "data", {}),
        "attachment_staged": (AttachmentStaged(received=1), "received", -1),
        "attachment_discarded": (AttachmentDiscarded(), "discarded", False),
    }


def _examples() -> dict[str, Example]:
    attachment = AttachmentInfo(id=_ATTACHMENT, name="a.txt", size=1, content_type="text/plain")
    return {
        **_chat_examples(attachment),
        **_receipt_examples(attachment),
        **_status_examples(),
        **_file_examples(attachment),
    }


def _wire_cases(examples: dict[str, Example]) -> str:
    cases: dict[str, dict[str, object]] = {}
    for name, (model, field, invalid) in examples.items():
        valid = model.model_dump(mode="json")
        cases[name] = {"valid": valid, "invalid": {**valid, field: invalid}}
    return json.dumps(cases, indent=2, sort_keys=True) + "\n"


def test_owner_models_and_shared_web_wire_fixtures_agree() -> None:
    examples = _examples()
    assert _FIXTURE.read_text() == _wire_cases(examples)
    for model, field, invalid in examples.values():
        owner = type(model)
        valid = model.model_dump(mode="json")
        assert owner.model_validate_json(json.dumps(valid)) == model
        with pytest.raises(ValidationError):
            _ = owner.model_validate_json(json.dumps({**valid, field: invalid}))


if __name__ == "__main__":
    _ = _FIXTURE.write_text(_wire_cases(_examples()))
