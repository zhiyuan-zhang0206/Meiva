from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from base.agents.model.harness_models import resolve_harness_catalog_model
from base.api_contracts.agent_contract import harness_billing_of_source
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.pricing import CacheTokens, PriceBook, quote
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnResult

from .agy_record import AGY_BACKGROUND_TURN, AgyHostRecord, read_agy_sealed_planners
from .claude_record import ClaudeHostRecord, read_claude_sealed_rows
from .codex_record import CodexHostRecord, read_codex_sealed_rows

type BillingMode = Literal["subscription", "api"]


@dataclass(frozen=True, slots=True)
class HostUsageRow:
    call_id: str
    turn_inbox_id: int
    occurred_at: datetime
    billing_mode: BillingMode
    model: str
    calls: int
    tokens_in: int
    tokens_out: int
    tokens_reasoning: int
    cache_read: int | None
    cache_write_5m: int
    cache_write_1h: int
    cache_write_30m: int
    cost_usd: float | None
    priced: bool


def extract_provider_turn_usage(
    *,
    home: Path,
    workspace: Path,
    result: HostTurnResult,
    inbox_id: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    if result.harness == "claude_code":
        evidence = ClaudeHostRecord.model_validate_json(result.evidence_ref)
        rows = read_claude_sealed_rows(home, workspace, evidence)
        return _extract_claude_rows(
            rows,
            session_id=evidence.session_id,
            start=evidence.start,
            inbox_id=inbox_id,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
            prices=prices,
        )
    if result.harness == "codex":
        evidence = CodexHostRecord.model_validate_json(result.evidence_ref)
        rows = read_codex_sealed_rows(home, evidence)
        return _extract_codex_rows(
            rows,
            session_id=evidence.session_id,
            turn_id=evidence.turn_id,
            inbox_id=inbox_id,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
            prices=prices,
        )
    if result.harness == "antigravity" and result.provider_turn_id.startswith(AGY_BACKGROUND_TURN):
        return ()  # the proof of Antigravity's own turn names no planner rows to price
    if result.harness == "antigravity":
        evidence = AgyHostRecord.model_validate_json(result.evidence_ref)
        planners = read_agy_sealed_planners(home, evidence)
        return _extract_agy_planners(
            planners,
            session_id=evidence.session_id,
            start=evidence.start,
            inbox_id=inbox_id,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
            prices=prices,
        )
    return ()


def price_usage_row(
    *,
    call_id: str,
    turn_inbox_id: int,
    occurred_at: datetime,
    source: str | None,
    raw_model: str | None,
    calls: int,
    tokens_in: int,
    tokens_out: int,
    tokens_reasoning: int,
    cache_read: int | None,
    cache_write_5m: int,
    cache_write_1h: int,
    cache_write_30m: int,
    prices: PriceBook,
    has_tokens: bool = True,
) -> HostUsageRow:
    billing: BillingMode = (
        "subscription" if harness_billing_of_source(source).value == "subscription" else "api"
    )
    resolved_model = (
        resolve_harness_catalog_model(raw_model.strip(), prices)
        if raw_model and raw_model.strip()
        else ""
    )
    at_utc = _utc(occurred_at)
    cost_usd: float | None = None
    priced_flag = False
    if has_tokens and resolved_model and (tokens_in > 0 or tokens_out > 0):
        quoted = quote(
            resolved_model,
            tokens_in,
            tokens_out,
            CacheTokens(
                read=cache_read or 0,
                write_5m=cache_write_5m,
                write_1h=cache_write_1h,
                write_30m=cache_write_30m,
            ),
            at=at_utc,
            prices=prices,
        )
        if quoted is not None:
            cost_usd = float(quoted.exact_usd if quoted.exact_usd is not None else quoted.cost_usd)
            priced_flag = True
    return HostUsageRow(
        call_id=call_id,
        turn_inbox_id=turn_inbox_id,
        occurred_at=at_utc,
        billing_mode=billing,
        model=resolved_model or (raw_model.strip() if raw_model else ""),
        calls=max(1, calls),
        tokens_in=max(0, tokens_in),
        tokens_out=max(0, tokens_out),
        tokens_reasoning=max(0, tokens_reasoning),
        cache_read=None if cache_read is None else max(0, cache_read),
        cache_write_5m=max(0, cache_write_5m),
        cache_write_1h=max(0, cache_write_1h),
        cache_write_30m=max(0, cache_write_30m),
        cost_usd=cost_usd,
        priced=priced_flag,
    )


def _collect_claude_messages(
    rows: tuple[RecordRow, ...], *, start: int
) -> dict[str, tuple[Mapping[str, object], Mapping[str, object]]]:
    by_message: dict[str, tuple[Mapping[str, object], Mapping[str, object]]] = {}
    for row in rows:
        fields = row.fields
        if (
            fields.get("type") != "assistant"
            or fields.get("isSidechain") is True
            or fields.get("isApiErrorMessage") is True
        ):
            continue
        message = fields.get("message")
        if not is_object_dict(message) or message.get("model") == "<synthetic>":
            continue
        raw_id = message.get("id")
        msg_id = raw_id if isinstance(raw_id, str) and raw_id else f"offset:{start + row.offset}"
        by_message[msg_id] = (fields, message)
    return by_message


def _extract_claude_rows(
    rows: tuple[RecordRow, ...],
    *,
    session_id: str,
    start: int,
    inbox_id: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    by_message = _collect_claude_messages(rows, start=start)
    entries: list[HostUsageRow] = []
    for msg_id, (fields, message) in by_message.items():
        usage = message.get("usage")
        has_usage = is_object_dict(usage)
        usage_map = usage if has_usage else {}
        raw_model = _nonempty_str(message.get("model")) or fallback_model
        resolved = resolve_harness_catalog_model(raw_model, prices) if raw_model else ""
        raw_in = _nonneg_int(usage_map.get("input_tokens"))
        cache_read = _opt_nonneg_int(usage_map.get("cache_read_input_tokens"))
        cache_creation_total = _nonneg_int(usage_map.get("cache_creation_input_tokens"))
        w5m, w1h, w30m = _claude_cache_writes(usage_map, cache_creation_total, resolved, prices)
        write_total = max(cache_creation_total, w5m + w1h + w30m)
        tokens_in = raw_in + (cache_read or 0) + write_total
        tokens_out = _nonneg_int(usage_map.get("output_tokens"))
        occurred_at = _parse_ts(fields.get("timestamp")) or fallback_time
        entries.append(
            price_usage_row(
                call_id=f"claude:{session_id}:{msg_id}",
                turn_inbox_id=inbox_id,
                occurred_at=occurred_at,
                source="claude_code",
                raw_model=raw_model,
                calls=1,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_reasoning=0,
                cache_read=cache_read,
                cache_write_5m=w5m,
                cache_write_1h=w1h,
                cache_write_30m=w30m,
                prices=prices,
                has_tokens=has_usage and (tokens_in > 0 or tokens_out > 0),
            )
        )
    return tuple(entries)


def _claude_cache_writes(
    usage: Mapping[str, object],
    cache_creation_total: int,
    model: str,
    prices: PriceBook,
) -> tuple[int, int, int]:
    detail = usage.get("cache_creation")
    if is_object_dict(detail):
        w5m = _nonneg_int(detail.get("ephemeral_5m_input_tokens"))
        w1h = _nonneg_int(detail.get("ephemeral_1h_input_tokens"))
        if w5m or w1h:
            return w5m, w1h, 0
    if not cache_creation_total:
        return 0, 0, 0
    ttl = default_write_ttl(prices.vendor(model))
    return cache_write_tokens({"cache_creation": cache_creation_total}, default_ttl=ttl)


def _extract_codex_rows(
    rows: tuple[RecordRow, ...],
    *,
    session_id: str,
    turn_id: str,
    inbox_id: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    model = fallback_model
    for row in rows:
        if (
            row.fields.get("type") == "turn_context"
            and is_object_dict(payload := row.fields.get("payload"))
            and (ctx_model := _nonempty_str(payload.get("model"))) is not None
        ):
            model = ctx_model

    entries = _codex_token_usage_records(
        rows,
        session_id=session_id,
        turn_id=turn_id,
        inbox_id=inbox_id,
        model=model,
        fallback_time=fallback_time,
        prices=prices,
    )
    if entries:
        return entries
    return _codex_token_count_events(
        rows,
        session_id=session_id,
        turn_id=turn_id,
        inbox_id=inbox_id,
        model=model,
        fallback_time=fallback_time,
        prices=prices,
    )


def _codex_token_usage_records(
    rows: tuple[RecordRow, ...],
    *,
    session_id: str,
    turn_id: str,
    inbox_id: int,
    model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    seen: set[str] = set()
    entries: list[HostUsageRow] = []
    resolved = resolve_harness_catalog_model(model, prices) if model else ""
    ttl = default_write_ttl(prices.vendor(resolved))
    for index, row in enumerate(rows):
        if row.fields.get("type") != "token_usage_record":
            continue
        payload = row.fields.get("payload")
        if not is_object_dict(payload):
            continue
        sample = payload.get("usage")
        if not is_object_dict(sample):
            continue
        response_id = _nonempty_str(payload.get("response_id")) or f"{turn_id}:seq:{index}"
        if response_id in seen:
            continue
        seen.add(response_id)
        tokens_in = _nonneg_int(sample.get("input_tokens"))
        tokens_out = _nonneg_int(sample.get("output_tokens"))
        cache_read = _opt_nonneg_int(sample.get("cached_input_tokens"))
        cache_write = _nonneg_int(sample.get("cache_write_input_tokens"))
        w5m, w1h, w30m = cache_write_tokens({"cache_creation": cache_write}, default_ttl=ttl)
        reasoning = _nonneg_int(sample.get("reasoning_output_tokens"))
        occurred_at = _parse_ts(row.fields.get("timestamp")) or fallback_time
        entries.append(
            price_usage_row(
                call_id=f"codex:{session_id}:{response_id}",
                turn_inbox_id=inbox_id,
                occurred_at=occurred_at,
                source="codex",
                raw_model=model,
                calls=1,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_reasoning=reasoning,
                cache_read=cache_read,
                cache_write_5m=w5m,
                cache_write_1h=w1h,
                cache_write_30m=w30m,
                prices=prices,
                has_tokens=tokens_in > 0 or tokens_out > 0,
            )
        )
    return tuple(entries)


def _codex_token_count_events(
    rows: tuple[RecordRow, ...],
    *,
    session_id: str,
    turn_id: str,
    inbox_id: int,
    model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    seen_totals: set[tuple[int, int]] = set()
    entries: list[HostUsageRow] = []
    for index, row in enumerate(rows):
        if row.fields.get("type") != "event_msg":
            continue
        payload = row.fields.get("payload")
        if not is_object_dict(payload) or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not is_object_dict(info):
            continue
        last = info.get("last_token_usage")
        if not is_object_dict(last):
            continue
        total = info.get("total_token_usage")
        if is_object_dict(total):
            signature = (
                _nonneg_int(total.get("input_tokens")),
                _nonneg_int(total.get("output_tokens")),
            )
            if signature in seen_totals:
                continue
            seen_totals.add(signature)
        tokens_in = _nonneg_int(last.get("input_tokens"))
        tokens_out = _nonneg_int(last.get("output_tokens"))
        if not (tokens_in or tokens_out):
            continue
        cache_read = _opt_nonneg_int(last.get("cached_input_tokens"))
        reasoning = _nonneg_int(last.get("reasoning_output_tokens"))
        occurred_at = _parse_ts(row.fields.get("timestamp")) or fallback_time
        entries.append(
            price_usage_row(
                call_id=f"codex:{session_id}:{turn_id}:tc:{index}",
                turn_inbox_id=inbox_id,
                occurred_at=occurred_at,
                source="codex",
                raw_model=model,
                calls=1,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_reasoning=reasoning,
                cache_read=cache_read,
                cache_write_5m=0,
                cache_write_1h=0,
                cache_write_30m=0,
                prices=prices,
                has_tokens=True,
            )
        )
    return tuple(entries)


def _extract_agy_planners(
    planners: tuple[RecordRow, ...],
    *,
    session_id: str,
    start: int,
    inbox_id: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    entries: list[HostUsageRow] = []
    for row in planners:
        fields = dict(row.fields)
        raw_model = _nonempty_str(fields.get("model")) or fallback_model
        occurred_at = _parse_ts(fields.get("created_at")) or fallback_time
        call_id = f"agy:{session_id}:{start + row.offset}"
        has_tokens = (
            type(fields.get("input_tokens")) is int and type(fields.get("output_tokens")) is int
        )
        if has_tokens:
            cache_read = _opt_nonneg_int(fields.get("cache_read_tokens"))
            tokens_in = _nonneg_int(fields.get("input_tokens")) + (cache_read or 0)
            tokens_out = _nonneg_int(fields.get("output_tokens"))
            reasoning = _nonneg_int(fields.get("thinking_tokens"))
            entries.append(
                price_usage_row(
                    call_id=call_id,
                    turn_inbox_id=inbox_id,
                    occurred_at=occurred_at,
                    source="antigravity",
                    raw_model=raw_model,
                    calls=1,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    tokens_reasoning=reasoning,
                    cache_read=cache_read,
                    cache_write_5m=0,
                    cache_write_1h=0,
                    cache_write_30m=0,
                    prices=prices,
                    has_tokens=True,
                )
            )
        else:
            entries.append(
                price_usage_row(
                    call_id=call_id,
                    turn_inbox_id=inbox_id,
                    occurred_at=occurred_at,
                    source="antigravity",
                    raw_model=raw_model,
                    calls=1,
                    tokens_in=0,
                    tokens_out=0,
                    tokens_reasoning=0,
                    cache_read=None,
                    cache_write_5m=0,
                    cache_write_1h=0,
                    cache_write_30m=0,
                    prices=prices,
                    has_tokens=False,
                )
            )
    return tuple(entries)


def extract_agy_planner_usage(
    planners: tuple[RecordRow, ...],
    *,
    session_id: str,
    start: int,
    inbox_id: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> tuple[HostUsageRow, ...]:
    return _extract_agy_planners(
        planners,
        session_id=session_id,
        start=start,
        inbox_id=inbox_id,
        fallback_model=fallback_model,
        fallback_time=fallback_time,
        prices=prices,
    )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc(parsed)


def _nonempty_str(value: object) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def _nonneg_int(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def _opt_nonneg_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None
