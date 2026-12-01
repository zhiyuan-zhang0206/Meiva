from __future__ import annotations

import base64
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import cast

import pytest

from meiva_builtins.plugins.meiva_usage.parsers import (
    parse_anthropic_cost_report_page,
    parse_codex_primary_window,
    parse_openai_costs_page,
    sanitize_codex_rpc_error,
)
from meiva_builtins.plugins.meiva_usage.types import (
    UsageProbeError,
    email_from_jwt,
)


def test_email_from_jwt() -> None:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    payload = (
        base64.urlsafe_b64encode(b'{"email":"agent@example.com","sub":"123"}')
        .decode("ascii")
        .rstrip("=")
    )
    jwt_token = f"{header}.{payload}.sig"

    assert email_from_jwt(jwt_token) == "agent@example.com"
    assert email_from_jwt("invalid-jwt") is None
    assert email_from_jwt("") is None


def test_parse_codex_primary_window() -> None:
    p1 = {
        "rateLimits": {
            "primary": {
                "usedPercent": 42.0,
                "windowDurationMins": 1440,
                "resetsAt": 1790000000,
            }
        }
    }
    w1 = parse_codex_primary_window(p1)
    assert w1.used_percent == 42.0
    assert w1.window_minutes == 1440
    assert w1.resets_at is not None

    p2 = {
        "rateLimitsByLimitId": {
            "codex": {
                "primary": {
                    "usedPercent": 10.0,
                    "windowDurationMins": 300,
                }
            }
        }
    }
    w2 = parse_codex_primary_window(p2)
    assert w2.used_percent == 10.0
    assert w2.window_minutes == 300


def test_sanitize_codex_rpc_error() -> None:
    assert (
        sanitize_codex_rpc_error({"message": "token_revoked by server"})
        == "Session expired (token_revoked); sign in again"
    )
    assert (
        sanitize_codex_rpc_error({"code": 401, "message": "unauthorized"})
        == "Unauthorized (401); sign in again"
    )
    assert (
        sanitize_codex_rpc_error({"code": 403, "message": "forbidden"})
        == "Forbidden (403); check permissions"
    )
    assert (
        sanitize_codex_rpc_error({"code": 429, "message": "rate limit"})
        == "Rate limit exceeded; retry later"
    )

    err_with_bearer = "Error with Bearer ya29.a0AfH6SMD_1234567890abcdef"
    sanitized = sanitize_codex_rpc_error(err_with_bearer)
    assert "ya29" not in sanitized
    assert "[REDACTED]" in sanitized


def test_parse_openai_costs_page_basic() -> None:
    payload = {
        "data": [
            {
                "start_time": 1790000000,
                "results": [
                    {"amount": {"value": 1.75, "currency": "usd"}},
                    {"amount": {"value": 2, "currency": "usd"}},
                    {"amount": {"value": "0.50", "currency": "usd"}},
                ],
            }
        ],
        "has_more": False,
        "next_page": None,
    }
    page = parse_openai_costs_page(payload)
    dt = datetime.fromtimestamp(1790000000, tz=UTC).date()
    assert page.daily_usd == {dt: Decimal("4.25")}
    assert page.next_page is None


def test_parse_openai_costs_page_multi_bucket() -> None:
    t1 = 1790000000
    t2 = 1790086400
    d1 = datetime.fromtimestamp(t1, tz=UTC).date()
    d2 = datetime.fromtimestamp(t2, tz=UTC).date()

    payload = {
        "data": [
            {
                "start_time": t1,
                "results": [
                    {"amount": {"value": 10.0, "currency": "usd"}},
                ],
            },
            {
                "start_time": t2,
                "results": [
                    {"amount": {"value": 5.25, "currency": "usd"}},
                    {"amount": {"value": 4.75, "currency": "usd"}},
                ],
            },
        ],
        "has_more": True,
        "next_page": "cursor_page_2",
    }
    page = parse_openai_costs_page(payload)
    assert page.daily_usd[d1] == Decimal("10.0")
    assert page.daily_usd[d2] == Decimal("10.00")
    assert page.next_page == "cursor_page_2"


def test_parse_openai_costs_page_pagination_errors() -> None:
    with pytest.raises(UsageProbeError, match="indicated has_more but next_page is missing"):
        parse_openai_costs_page({"data": [], "has_more": True, "next_page": None})

    with pytest.raises(UsageProbeError, match="indicated has_more but next_page is missing"):
        parse_openai_costs_page({"data": [], "has_more": True, "next_page": "   "})


def test_parse_openai_costs_page_currency_validation() -> None:
    bad_payload = {
        "data": [
            {
                "start_time": 1790000000,
                "results": [{"amount": {"value": 5.0, "currency": "eur"}}],
            }
        ]
    }
    with pytest.raises(UsageProbeError, match="Unsupported currency in OpenAI costs: eur"):
        parse_openai_costs_page(bad_payload)


def test_parse_openai_costs_page_invalid_payload() -> None:
    with pytest.raises(UsageProbeError, match="missing data list"):
        parse_openai_costs_page({})

    with pytest.raises(UsageProbeError, match="Invalid bucket"):
        parse_openai_costs_page({"data": ["not-a-dict"]})

    with pytest.raises(UsageProbeError, match="missing valid start_time"):
        parse_openai_costs_page({"data": [{"start_time": "invalid"}]})

    with pytest.raises(UsageProbeError, match="missing results list"):
        parse_openai_costs_page({"data": [{"start_time": 1790000000}]})

    with pytest.raises(UsageProbeError, match="missing amount object"):
        empty_res_payload: dict[str, object] = {
            "data": [{"start_time": 1790000000, "results": [cast(dict[str, object], {})]}]
        }
        parse_openai_costs_page(empty_res_payload)


def test_parse_anthropic_cost_report_page_basic() -> None:
    payload = {
        "data": [
            {
                "starting_at": "2026-10-01T00:00:00Z",
                "results": [
                    {"amount": "123.45", "currency": "USD"},
                    {"amount": "200", "currency": "USD"},
                ],
            }
        ],
        "has_more": False,
    }
    page = parse_anthropic_cost_report_page(payload)
    assert page.daily_usd == {date(2026, 10, 1): Decimal("3.2345")}
    assert page.next_page is None


def test_parse_anthropic_cost_report_page_multi_bucket_and_pagination() -> None:
    payload = {
        "data": [
            {
                "starting_at": "2026-10-01T00:00:00Z",
                "results": [{"amount": "1000", "currency": "USD"}],
            },
            {
                "starting_at": "2026-10-02T00:00:00Z",
                "results": [{"amount": "500", "currency": "USD"}],
            },
        ],
        "has_more": True,
        "next_page": "anthropic_cursor_123",
    }
    page = parse_anthropic_cost_report_page(payload)
    assert page.daily_usd[date(2026, 10, 1)] == Decimal("10.00")
    assert page.daily_usd[date(2026, 10, 2)] == Decimal("5.00")
    assert page.next_page == "anthropic_cursor_123"


def test_parse_anthropic_cost_report_page_pagination_errors() -> None:
    with pytest.raises(UsageProbeError, match="indicated has_more but next_page is missing"):
        parse_anthropic_cost_report_page({"data": [], "has_more": True, "next_page": None})


def test_parse_anthropic_cost_report_page_currency_validation() -> None:
    bad_payload = {
        "data": [
            {
                "starting_at": "2026-10-01T00:00:00Z",
                "results": [{"amount": "500", "currency": "gbp"}],
            }
        ]
    }
    with pytest.raises(UsageProbeError, match="Unsupported currency in Anthropic cost report: gbp"):
        parse_anthropic_cost_report_page(bad_payload)


def test_parse_anthropic_cost_report_page_invalid_payload() -> None:
    with pytest.raises(UsageProbeError, match="missing data list"):
        parse_anthropic_cost_report_page({})

    with pytest.raises(UsageProbeError, match="Invalid bucket"):
        parse_anthropic_cost_report_page({"data": ["not-a-dict"]})

    with pytest.raises(UsageProbeError, match="missing starting_at"):
        empty_bucket_payload: dict[str, object] = {"data": [cast(dict[str, object], {})]}
        parse_anthropic_cost_report_page(empty_bucket_payload)
