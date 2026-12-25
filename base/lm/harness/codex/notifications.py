from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from base.api_contracts.harness.arp.events import RateLimitObserved, ToolProgress
from base.host.boundary.json_values import is_object_dict, is_object_list

type JsonObject = dict[str, object]
type RequestParams = Mapping[str, object]


def _as_object(value: object) -> JsonObject:
    return value if is_object_dict(value) else {}


def _as_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _as_timestamp(value: object) -> int | None:
    number = _as_number(value)
    if number is None or number <= 0:
        return None
    return int(number)


def _as_text_tuple(value: object) -> tuple[str, ...]:
    if not is_object_list(value):
        return ()
    return tuple(entry for entry in value if isinstance(entry, str) and entry)


def rate_limits_from(
    params: RequestParams, *, session_id: str | None = None
) -> list[RateLimitObserved]:
    """Translate Codex `account/rateLimits/updated` into canonical `RateLimitObserved` events."""
    rate_limits = _as_object(params.get("rateLimits"))
    if not rate_limits:
        return []
    limit_id = _as_text(rate_limits.get("limitId"))
    reached_type = _as_text(rate_limits.get("rateLimitReachedType"))
    spend_reached = rate_limits.get("spendControlReached") is True
    limit_reached = bool(reached_type) or spend_reached
    events: list[RateLimitObserved] = []
    for slot in ("primary", "secondary"):
        window = _as_object(rate_limits.get(slot))
        used = _as_number(window.get("usedPercent"))
        if used is None or used < 0:
            continue
        status = "rejected" if limit_reached or used >= 100.0 else "allowed"
        rate_limit_type = slot if limit_id in (None, "codex") else f"{limit_id}:{slot}"
        events.append(
            RateLimitObserved(
                status=status,
                utilization=used / 100.0,
                resets_at=_as_timestamp(window.get("resetsAt")),
                rate_limit_type=rate_limit_type,
                session_id=session_id,
            )
        )
    if not events and limit_reached:
        events.append(
            RateLimitObserved(
                status="rejected",
                utilization=None,
                resets_at=None,
                rate_limit_type=limit_id or "codex",
                session_id=session_id,
            )
        )
    return events


@dataclass(frozen=True, slots=True)
class ModelReroute:
    from_model: str | None
    to_model: str
    reason: str | None


def model_reroute_from(params: RequestParams) -> ModelReroute | None:
    raw_to = _as_text(params.get("toModel"))
    if not raw_to or not raw_to.strip():
        return None
    raw_from = _as_text(params.get("fromModel"))
    from_model = raw_from.strip() if raw_from and raw_from.strip() else None
    raw_reason = _as_text(params.get("reason"))
    reason = raw_reason.strip() if raw_reason and raw_reason.strip() else None
    return ModelReroute(from_model=from_model, to_model=raw_to.strip(), reason=reason)


def mcp_tool_progress_from(params: RequestParams, *, turn_id: str) -> ToolProgress | None:
    item_id = _as_text(params.get("itemId"))
    message = _as_text(params.get("message"))
    if not item_id or message is None:
        return None
    return ToolProgress(turn_id=turn_id, tool_use_id=item_id, message=message)


@dataclass(frozen=True, slots=True)
class SafetyBuffering:
    model: str | None
    show_buffering_ui: bool
    faster_model: str | None
    reasons: tuple[str, ...]
    use_cases: tuple[str, ...]


def safety_buffering_from(params: RequestParams) -> SafetyBuffering:
    return SafetyBuffering(
        model=_as_text(params.get("model")),
        show_buffering_ui=params.get("showBufferingUi") is True,
        faster_model=_as_text(params.get("fasterModel")),
        reasons=_as_text_tuple(params.get("reasons")),
        use_cases=_as_text_tuple(params.get("useCases")),
    )


@dataclass(frozen=True, slots=True)
class AuthRecovery:
    provider: str | None
    message: str | None


def auth_recovery_from(params: RequestParams) -> AuthRecovery:
    return AuthRecovery(
        provider=_as_text(params.get("provider")),
        message=_as_text(params.get("message")),
    )
