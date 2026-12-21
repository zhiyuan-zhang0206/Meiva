"""Incremental read-only usage and model reader for a Codex thread rollout JSONL."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from base.api_contracts.external_bridge.wire import BridgeUsage
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.desktop import validated_reasoning_effort
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    RecordReadBudgetError,
)
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl

_log = logging.getLogger(__name__)


def _nonneg_int(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def _opt_nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _nonempty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _read_block(path: Path, offset: int, bound: int) -> Block:
    record = RecordFile(path)
    width = min(BLOCK_BYTES, bound - offset)
    block = record.rows_forward(offset, width)
    if block.end == offset and bound > offset + width:
        block = record.rows_forward(offset, min(MAX_BLOCK_BYTES, bound - offset))
    if block.end == offset and bound - offset >= MAX_BLOCK_BYTES:
        raise RecordReadBudgetError("A Codex rollout row exceeds the read limit")
    return block


def _occurred_at(raw_ts: object, fallback_ts: float) -> str | None:
    parsed = stamp_of(raw_ts)
    if parsed is not None:
        return parsed.astimezone(UTC).isoformat()
    if math.isfinite(fallback_ts) and fallback_ts > 0:
        return datetime.fromtimestamp(fallback_ts, tz=UTC).isoformat()
    return None


@dataclass(slots=True)
class CodexRolloutUsage:
    """Incrementally read `token_usage_record` and model settings from one rollout JSONL."""

    path: Path
    thread_id: str
    clock: Callable[[], float] | None = None
    last_model: str | None = field(default=None, init=False)
    last_effort: str | None = field(default=None, init=False)
    _seen_response_ids: set[str] = field(default_factory=set, init=False)
    _file_id: str | None = field(default=None, init=False)

    def _reset_if_replaced(self, file_id: str, size: int, offset: int) -> int:
        if (self._file_id is not None and self._file_id != file_id) or size < offset:
            self._seen_response_ids.clear()
            self.last_model = None
            self.last_effort = None
            self._file_id = file_id
            return 0
        self._file_id = file_id
        return offset

    def _observe_settings(self, row: FileRow) -> None:
        row_type = row.row.get("type")
        payload = row.row.get("payload")
        if not is_object_dict(payload):
            return
        if row_type == "event_msg" and payload.get("type") == "thread_settings_applied":
            settings = payload.get("thread_settings")
            if not is_object_dict(settings):
                return
            model = _nonempty_str(settings.get("model"))
            if model is not None:
                self.last_model = model
            if "reasoning_effort" in settings:
                self.last_effort = validated_reasoning_effort(settings.get("reasoning_effort"))
            return
        if row_type == "turn_context" and self.last_model is None:
            model = _nonempty_str(payload.get("model"))
            if model is not None:
                self.last_model = model

    def _usage_from_row(
        self,
        row: FileRow,
        *,
        default_model: str | None,
        skip_turns: Collection[str],
    ) -> BridgeUsage | None:
        if row.row.get("type") != "token_usage_record":
            return None
        payload = row.row.get("payload")
        if not is_object_dict(payload):
            return None
        turn_id = _nonempty_str(payload.get("turn_id")) or ""
        if turn_id and turn_id in skip_turns:
            return None
        sample = payload.get("usage")
        if not is_object_dict(sample):
            return None
        response_id = _nonempty_str(payload.get("response_id")) or f"offset:{row.offset}"
        if response_id in self._seen_response_ids:
            return None
        tokens_in = _nonneg_int(sample.get("input_tokens"))
        tokens_out = _nonneg_int(sample.get("output_tokens"))
        if tokens_in == 0 and tokens_out == 0:
            return None
        fallback = self.clock() if self.clock is not None else 0.0
        occurred_at = _occurred_at(row.row.get("timestamp"), fallback)
        if occurred_at is None:
            return None
        self._seen_response_ids.add(response_id)
        model = self.last_model or default_model
        cache_read = _opt_nonneg_int(sample.get("cached_input_tokens"))
        cache_write = _nonneg_int(sample.get("cache_write_input_tokens"))
        w5m, w1h, w30m = cache_write_tokens(
            {"cache_creation": cache_write}, default_ttl=default_write_ttl(model)
        )
        return BridgeUsage(
            call_id=f"codex:{self.thread_id}:{response_id}",
            occurred_at=occurred_at,
            model=model,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cache_read_tokens=cache_read,
            cache_write_5m=w5m,
            cache_write_1h=w1h,
            cache_write_30m=w30m,
            reasoning_tokens=_nonneg_int(sample.get("reasoning_output_tokens")),
            has_tokens=True,
        )

    def read_new(
        self,
        offset: int,
        *,
        default_model: str | None,
        skip_turns: Collection[str] = (),
    ) -> tuple[int, list[BridgeUsage]] | None:
        """Read newly appended rollout usage rows starting at `offset`.

        Returns `None` when the rollout file is missing or unreadable locally.
        """
        try:
            info = self.path.stat()
            if not self.path.is_file():
                return None
            file_id = f"{info.st_dev}:{info.st_ino}"
            cursor = self._reset_if_replaced(file_id, info.st_size, max(0, offset))
            if cursor >= info.st_size:
                return cursor, []
            emitted: list[BridgeUsage] = []
            while cursor < info.st_size:
                block = _read_block(self.path, cursor, info.st_size)
                if block.end == cursor:
                    break
                for row in block.rows:
                    self._observe_settings(row)
                    usage = self._usage_from_row(
                        row, default_model=default_model, skip_turns=skip_turns
                    )
                    if usage is not None:
                        emitted.append(usage)
                cursor = block.end
            return cursor, emitted
        except (OSError, RecordReadBudgetError, ValueError) as error:
            _log.debug("Codex rollout usage unavailable (%s)", type(error).__name__)
            return None
