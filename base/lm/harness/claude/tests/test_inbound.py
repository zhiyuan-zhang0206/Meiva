from __future__ import annotations

from datetime import UTC, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from base.api_contracts.harness.arp.events import (
    RateLimitObserved,
    SessionStarted,
)
from base.lm.harness.claude.delivery import user_message
from base.lm.harness.claude.inbound import (
    CRON_EXPIRY_SECONDS,
    BackgroundTasks,
    MessageKind,
    ScheduledWork,
    SessionIdentity,
    cron_zone_name,
    is_tool_result,
    message_kind,
    started_identity,
)
from base.lm.harness.claude.mapping import map_message, parse_assistant_error
from base.lm.harness.delivery import AudioBlock, FileBlock, HarnessInput, VideoBlock


def test_frame_type_and_subtype_decide_message_kind() -> None:
    assert message_kind({"type": "result", "subtype": "success"}) is MessageKind.RESULT
    assert (
        message_kind({"type": "system", "subtype": "task_notification"})
        is MessageKind.TASK_NOTIFICATION
    )
    assert message_kind({"type": "system", "subtype": "task_started"}) is MessageKind.TASK_STARTED
    assert message_kind({"type": "system", "subtype": "task_updated"}) is MessageKind.TASK_UPDATED
    assert message_kind({"type": "system", "subtype": "task_progress"}) is MessageKind.SESSION
    assert message_kind({"type": "system", "subtype": "init"}) is MessageKind.SESSION
    assert message_kind({"type": "system", "subtype": "future_subtype"}) is MessageKind.SESSION
    assert message_kind({"type": "rate_limit_event"}) is MessageKind.SESSION
    assert message_kind({"type": "future_top_level_event"}) is MessageKind.SESSION
    assert message_kind({"type": "assistant"}) is MessageKind.TURN
    assert message_kind({"type": "user"}) is MessageKind.TURN
    assert message_kind({"type": "stream_event"}) is MessageKind.TURN


def test_a_user_message_is_a_tool_result_only_when_it_carries_a_tool_result_block() -> None:
    assert is_tool_result(
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}}
    )
    assert not is_tool_result({"type": "user", "message": {"content": "an input echo"}})
    assert not is_tool_result({"type": "user", "message": {"content": []}})


def test_a_started_task_stays_open_until_a_report_or_a_terminal_update() -> None:
    tasks = BackgroundTasks().started("t1").started("t2")

    assert tasks.open_task_ids == ("t1", "t2")
    assert tasks.reported("t1").open_task_ids == ("t2",)
    assert tasks.started("").open_task_ids == ("t1", "t2")
    assert BackgroundTasks().open_task_ids == ()


def test_only_a_terminal_status_closes_a_task() -> None:
    tasks = BackgroundTasks().started("t1").started("t2")

    for status in ("completed", "failed", "stopped", "killed"):
        assert tasks.updated("t1", status).open_task_ids == ("t2",), status
    assert tasks.updated("t1", "running").open_task_ids == ("t1", "t2")
    assert tasks.updated("t1", None).open_task_ids == ("t1", "t2")


def test_the_init_names_the_session_and_the_model_unless_it_reports_neither() -> None:
    named = SessionStarted(session_id="sess-a", model="model-a", cwd=None)
    blank = SessionStarted(session_id="", model=None, cwd=None)

    assert started_identity(named, session_id="sess-old", model="model-old") == SessionIdentity(
        session_id="sess-a", model="model-a"
    )
    assert started_identity(blank, session_id="sess-old", model="model-old") == SessionIdentity(
        session_id="sess-old", model="model-old"
    )


def test_raw_rate_limit_event_keeps_rejection_and_reset() -> None:
    event = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "rejected",
            "resetsAt": 1797613200,
            "rateLimitType": "five_hour",
        },
        "uuid": "fixture-rate-limit",
        "session_id": "session",
    }
    assert map_message(event, turn_id="turn") == [
        RateLimitObserved("rejected", None, 1797613200, "five_hour", "turn", "session")
    ]


def test_raw_assistant_frame_preserves_is_api_error_message() -> None:
    frame = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "apiErrorStatus": 401,
        "message": {
            "model": "<synthetic>",
            "content": [{"type": "text", "text": "Authentication expired"}],
        },
    }
    error = parse_assistant_error(frame)
    assert error is not None
    assert error.api_error_status == 401
    assert error.text == "Authentication expired"
    assert map_message(frame, turn_id="turn-1") == []


def test_recurring_cron_defaults_to_thirty_day_expiry() -> None:
    assert CRON_EXPIRY_SECONDS == 30 * 24 * 3600.0
    start = 1_700_000_000.0
    scheduled = (
        ScheduledWork()
        .tool_used("c1", "CronCreate", {"cron": "0 * * * *", "prompt": "check"})
        .tool_returned(
            "c1",
            content="Scheduled recurring job job1.",
            is_error=False,
            structured={"id": "job1", "recurring": True},
            now=start,
        )
    )

    assert len(scheduled.pending_at(start + 8 * 86400.0)) == 1
    assert len(scheduled.pending_at(start + 30 * 86400.0 - 1.0)) == 1
    assert scheduled.pending_at(start + 30 * 86400.0) == ()
    assert scheduled.pending_at(start + 30 * 86400.0 + 1.0) == ()
    expiry = start + CRON_EXPIRY_SECONDS
    for observation in (expiry - 60, expiry - 1):
        [item] = scheduled.reported_at(observation, lambda _expr, after: after + 60)
        assert item.cron_expr == "0 * * * *"
        assert item.scheduled_at is None


def test_cron_list_and_explicit_lifetime_overrides() -> None:
    start = 1_700_000_000.0
    listed = (
        ScheduledWork()
        .tool_used("l1", "CronList", {})
        .tool_returned(
            "l1",
            content="",
            is_error=False,
            structured={
                "jobs": [{"id": "job2", "cron": "0 * * * *", "prompt": "check", "recurring": True}]
            },
            now=start,
        )
    )
    assert len(listed.pending_at(start + 8 * 86400.0)) == 1
    assert listed.pending_at(start + 30 * 86400.0) == ()

    explicit_days = (
        ScheduledWork()
        .tool_used("c2", "CronCreate", {"cron": "0 * * * *", "prompt": "check"})
        .tool_returned(
            "c2",
            content="Scheduled recurring job job3. Auto-expires after 7 days.",
            is_error=False,
            structured={"id": "job3", "recurring": True},
            now=start,
        )
    )
    assert len(explicit_days.pending_at(start + 7 * 86400.0 - 1.0)) == 1
    assert explicit_days.pending_at(start + 7 * 86400.0) == ()

    explicit_ms = (
        ScheduledWork()
        .tool_used("c3", "CronCreate", {"cron": "0 * * * *", "prompt": "check"})
        .tool_returned(
            "c3",
            content="Scheduled recurring job job4.",
            is_error=False,
            structured={"id": "job4", "recurring": True, "maxAgeMs": 5 * 86400 * 1000},
            now=start,
        )
    )
    assert len(explicit_ms.pending_at(start + 5 * 86400.0 - 1.0)) == 1
    assert explicit_ms.pending_at(start + 5 * 86400.0) == ()


def test_cron_zone_name() -> None:
    assert cron_zone_name(None) is None
    assert cron_zone_name(ZoneInfo("Asia/Shanghai")) == "Asia/Shanghai"
    assert cron_zone_name(UTC) == "UTC"
    assert cron_zone_name(timezone(timedelta(hours=8))) == "UTC+08:00"


def test_recurring_cron_metadata_and_list_delete() -> None:
    start = 1_700_000_000.0
    scheduled = (
        ScheduledWork()
        .tool_used("c1", "CronCreate", {"cron": " 0 * * * * ", "prompt": "check"})
        .tool_returned(
            "c1",
            content="Scheduled recurring job job1.",
            is_error=False,
            structured={"id": "job1", "recurring": True},
            now=start,
        )
        .tool_used(
            "c2",
            "CronCreate",
            {"cron": "30 20 21 12 *", "prompt": "once", "recurring": False},
        )
        .tool_returned(
            "c2",
            content="Scheduled one-shot task job2.",
            is_error=False,
            structured={"id": "job2", "recurring": False},
            now=start,
        )
    )
    items = {
        item.item_id: item
        for item in scheduled.reported_at(
            start, lambda expr, after: after + 60.0 if expr else None, timezone="Asia/Shanghai"
        )
    }
    assert (items["job1"].cron_expr, items["job1"].timezone, items["job1"].scheduled_at) == (
        "0 * * * *",
        "Asia/Shanghai",
        start + 60.0,
    )
    assert (items["job2"].cron_expr, items["job2"].timezone) == (None, None)

    deleted = scheduled.tool_used("d1", "CronDelete", {"id": "job1"}).tool_returned(
        "d1", content="Deleted", is_error=False, structured={}, now=start + 1
    )
    assert [item.item_id for item in deleted.reported_at(start + 1, lambda _expr, _after: 1.0)] == [
        "job2"
    ]

    listed = (
        ScheduledWork()
        .tool_used("l1", "CronList", {})
        .tool_returned(
            "l1",
            content="",
            is_error=False,
            structured={
                "jobs": [
                    {
                        "id": "job3",
                        "cron": "*/15 * * * *",
                        "prompt": "tick",
                        "recurring": True,
                    }
                ]
            },
            now=start,
        )
    )
    [listed_item] = listed.reported_at(start, lambda _expr, after: after + 900.0, timezone="UTC")
    assert (listed_item.cron_expr, listed_item.timezone, listed_item.scheduled_at) == (
        "*/15 * * * *",
        "UTC",
        start + 900.0,
    )


@pytest.mark.parametrize(
    "block",
    [
        AudioBlock("audio/wav", "YQ=="),
        VideoBlock("video/mp4", "YQ=="),
        FileBlock("application/pdf", "YQ=="),
    ],
)
def test_claude_rejects_non_image_media_blocks(block: AudioBlock | VideoBlock | FileBlock) -> None:
    with pytest.raises(TypeError, match="Claude Code does not support"):
        _ = user_message(HarnessInput("k-media", (block,)))
