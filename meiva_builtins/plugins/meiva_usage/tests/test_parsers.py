from __future__ import annotations

from meiva_builtins.plugins.meiva_usage.parsers import (
    parse_codex_subscription_windows,
    sanitize_codex_rpc_error,
)


def test_parse_codex_subscription_windows_reads_either_limits_shape() -> None:
    p1 = {
        "rateLimits": {
            "primary": {
                "usedPercent": 42.0,
                "windowDurationMins": 1440,
                "resetsAt": 1790000000,
            }
        }
    }
    w1, no_secondary = parse_codex_subscription_windows(p1)
    assert w1 is not None and no_secondary is None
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
    w2, _ = parse_codex_subscription_windows(p2)
    assert w2 is not None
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
