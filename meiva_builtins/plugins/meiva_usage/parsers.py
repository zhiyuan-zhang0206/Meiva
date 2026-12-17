# meiva:note
# Pure payload and credential parsing functions for meiva_usage.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TypeGuard

from meiva_builtins.plugins.meiva_usage.types import (
    RateWindow,
    UsageProbeError,
    parse_timestamp_opt,
)

__all__ = (
    "parse_codex_subscription_windows",
    "sanitize_codex_rpc_error",
)


def _is_mapping(val: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(val, Mapping)


def _find_codex_limits(payload: Mapping[str, object]) -> Mapping[str, object] | None:
    limits_by_id = payload.get("rateLimitsByLimitId")
    if _is_mapping(limits_by_id):
        codex_limits = limits_by_id.get("codex")
        if _is_mapping(codex_limits) and codex_limits.get("limitId") in (None, "codex"):
            return codex_limits
    rate_limits = payload.get("rateLimits")
    if _is_mapping(rate_limits) and rate_limits.get("limitId") in (None, "codex"):
        return rate_limits
    return None


def parse_codex_subscription_windows(
    payload: Mapping[str, object],
) -> tuple[RateWindow | None, RateWindow | None]:
    limits = _find_codex_limits(payload)
    if limits is None:
        return None, None
    return _optional_codex_window(limits.get("primary")), _optional_codex_window(
        limits.get("secondary")
    )


def _optional_codex_window(candidate: object) -> RateWindow | None:
    if _is_mapping(candidate) and candidate.get("usedPercent") is not None:
        return _parse_codex_window(candidate)
    return None


def _parse_codex_window(candidate: Mapping[str, object]) -> RateWindow:
    used_pct_raw = candidate.get("usedPercent")
    if used_pct_raw is None:
        raise UsageProbeError("Codex primary window missing usedPercent")
    used_percent = float(str(used_pct_raw))

    window_mins = candidate.get("windowDurationMins")
    window_minutes = int(str(window_mins)) if window_mins is not None else None

    resets_at = parse_timestamp_opt(candidate.get("resetsAt"))
    return RateWindow(
        used_percent=used_percent,
        resets_at=resets_at,
        window_minutes=window_minutes,
    )


def _is_token_revoked(combined: str) -> bool:
    return "token_revoked" in combined or "token revoked" in combined


def _is_unauthorized(combined: str, code: int | None, message: str) -> bool:
    return "unauthorized" in combined or code in (401, -32401) or "401" in message


def _is_forbidden(combined: str, code: int | None, message: str) -> bool:
    return "forbidden" in combined or code in (403, -32403) or "403" in message


def _is_rate_limited(combined: str, code: int | None, message: str) -> bool:
    return "rate_limit" in combined or "rate limit" in combined or code == 429 or "429" in message


def _match_known_rpc_error(combined: str, code: int | None, message: str) -> str | None:
    if _is_token_revoked(combined):
        return "Session expired (token_revoked); sign in again"
    if _is_unauthorized(combined, code, message):
        return "Unauthorized (401); sign in again"
    if _is_forbidden(combined, code, message):
        return "Forbidden (403); check permissions"
    if _is_rate_limited(combined, code, message):
        return "Rate limit exceeded; retry later"
    return None


def sanitize_codex_rpc_error(error_payload: object) -> str:
    code: int | None = None
    message = ""
    data_str = ""

    if _is_mapping(error_payload):
        code_val = error_payload.get("code")
        if isinstance(code_val, int):
            code = code_val
        message = str(error_payload.get("message", ""))
        data_str = str(error_payload.get("data", ""))
    elif isinstance(error_payload, str):
        message = error_payload

    known = _match_known_rpc_error(f"{message} {data_str}".lower(), code, message)
    if known is not None:
        return known

    clean = re.sub(r"Bearer\s+[A-Za-z0-9_\-\.]+", "Bearer [REDACTED]", message)
    clean = re.sub(r"[a-f0-9]{32,}", "[REDACTED]", clean)
    clean = clean.strip()
    if not clean:
        return f"Codex RPC error ({code})" if code is not None else "Codex RPC error"
    if len(clean) > 80:
        clean = clean[:77] + "..."
    return clean
