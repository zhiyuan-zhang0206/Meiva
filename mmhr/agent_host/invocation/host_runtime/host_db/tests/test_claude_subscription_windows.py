import json
from datetime import UTC, datetime

import pytest

from base.api_contracts.host.transport.status import SubscriptionWindow
from mmhr.agent_host.invocation.host_runtime.host_db.claude_subscription_windows import (
    parse_claude_usage_json,
)

_NOW = datetime(2030, 12, 29, 16, 45, tzinfo=UTC)


def _result(text: str, **fields: object) -> dict[str, object]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 0,
        "result": text,
        **fields,
    }


def test_claude_usage_reads_only_subscription_windows_above_breakdown() -> None:
    report = """You are currently using your subscription to power your Claude Code usage

Current session: 22.5% used · resets 5:30pm (America/New_York)
Current week (all models): 0% used · day 1 of 7 · resets Jan 4, 2031 at 10pm (Asia/Singapore)
Current week (Fable): 90% used · resets Jan 4, 2031 at 10pm (Asia/Singapore)
Current week (Sonnet): 60% used
Current week (Opus): 80% used

What's contributing to your usage?
Current session: 88% used · resets 5pm (Asia/Singapore)
"""
    raw = json.dumps([{"type": "system", "subtype": "init"}, _result(report)])

    assert parse_claude_usage_json(raw, now=_NOW) == (
        SubscriptionWindow(
            name="session",
            remaining_percent=77.5,
            duration_minutes=300,
            resets_at=datetime(2030, 12, 29, 22, 30, tzinfo=UTC),
        ),
        SubscriptionWindow(
            name="weekly",
            remaining_percent=100.0,
            duration_minutes=10080,
            resets_at=datetime(2031, 1, 4, 14, tzinfo=UTC),
        ),
    )


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("5pm (Asia/Singapore)", datetime(2030, 12, 30, 9, tzinfo=UTC)),
        ("5:30pm (America/Los_Angeles)", datetime(2030, 12, 30, 1, 30, tzinfo=UTC)),
        ("Jan 4 at 10pm (Asia/Singapore)", datetime(2031, 1, 4, 14, tzinfo=UTC)),
        ("Jan 4, 10:30am (Asia/Singapore)", datetime(2031, 1, 4, 2, 30, tzinfo=UTC)),
        ("Jan 4, 2031, 10pm (Asia/Singapore)", datetime(2031, 1, 4, 14, tzinfo=UTC)),
        ("Jul 4 at 10pm (America/New_York)", datetime(2031, 7, 5, 2, tzinfo=UTC)),
        ("Dec 29 at 11pm (Asia/Singapore)", datetime(2031, 12, 29, 15, tzinfo=UTC)),
        ("25pm (Asia/Singapore)", None),
        ("5pm (Invalid/Zone)", None),
        ("Feb 30, 2031 at 5pm (UTC)", None),
        ("later", None),
    ],
)
def test_weekly_reset_is_utc_and_session_can_be_absent(
    when: str, expected: datetime | None
) -> None:
    raw = json.dumps(_result(f"Current week (all models): 100% used · resets {when}"))

    assert parse_claude_usage_json(raw, now=_NOW) == (
        SubscriptionWindow(
            name="weekly", remaining_percent=0.0, duration_minutes=10080, resets_at=expected
        ),
    )


def test_reset_can_use_second_occurrence_of_a_repeated_dst_hour() -> None:
    raw = json.dumps(_result("Current session: 1% used · resets 1:30am (America/New_York)"))
    [window] = parse_claude_usage_json(raw, now=datetime(2031, 11, 2, 5, 45, tzinfo=UTC))

    assert window.resets_at == datetime(2031, 11, 2, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not JSON",
        "[]",
        '{"type":"system"}',
        '{"type":"result","subtype":"success","is_error":false,"result":"Current session: 1% used"}',
        json.dumps(_result("Current session: 1% used", is_error=True)),
        json.dumps(_result("Current session: 1% used", subtype="error_during_execution")),
        json.dumps(_result("Current session: 1% used", num_turns=1)),
        json.dumps(_result("Current session: 1% used", num_turns=False)),
        json.dumps([_result("Current session: 1% used"), {"type": "error"}]),
        json.dumps([_result("Current session: 1% used"), _result("Current session: 2% used")]),
        json.dumps(_result("Current session: 101% used\nCurrent week (Sonnet): 20% used")),
        json.dumps(_result("Current session: 1% used\nCurrent session: 2% used")),
        json.dumps(_result("What's contributing to your usage?\nCurrent session: 25% used")),
    ],
)
def test_claude_usage_rejects_output_without_a_zero_turn_usage_report(raw: str) -> None:
    assert parse_claude_usage_json(raw, now=_NOW) == ()
