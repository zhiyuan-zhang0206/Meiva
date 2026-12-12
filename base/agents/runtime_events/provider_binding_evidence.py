import os
from pathlib import Path
from typing import Protocol, override

from base.agents.history.runtime_locators import RecordBodyLocator, anchor_digest
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import LoadSent, read_sealed_record_bodies
from base.agents.runtime_events.provider_binding_model import (
    BindingCheck,
    BindingFailure,
    StoredBinding,
    UnsupportedHarnessError,
)
from base.lm.harness.claude.transcript.output_evidence import LocatorMiss, read_record_span
from base.lm.harness.session.transcript.record_file import (
    Block,
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
    extend_jsonl_anchor,
)


class SpanReader(Protocol):
    def __call__(
        self,
        claude_home: Path,
        workspace: Path,
        session: str,
        *,
        low: int,
        end: int,
        max_bytes: int,
    ) -> bytes | LocatorMiss: ...


def verify_record_binding(
    claude_home: Path,
    workspace: Path,
    binding: StoredBinding,
    *,
    max_bytes: int,
    read_span: SpanReader = read_record_span,
) -> BindingCheck:
    batch = binding.batch
    if batch.harness != "claude_code":
        raise UnsupportedHarnessError(f"The Claude path verifier cannot take {batch.harness}")
    low = max(0, batch.floor - 1)
    data = read_span(
        claude_home, workspace, batch.session_id, low=low, end=batch.sealed_end, max_bytes=max_bytes
    )
    if isinstance(data, LocatorMiss):
        return BindingCheck((BindingFailure(data.reason),))
    return verify_record_binding_bytes(data, low, binding)


def verify_record_binding_bytes(
    data: bytes,
    low: int,
    binding: StoredBinding,
    *,
    source: RecordFile | None = None,
    load_sent: LoadSent = lambda _until, _wanted: {},
) -> BindingCheck:
    batch = binding.batch
    if not data.endswith(b"\n") or (batch.floor and data[:1] != b"\n"):
        return BindingCheck((BindingFailure("boundary"),))
    file = _Snapshot(data, low, source)
    failures: list[BindingFailure] = []
    if extend_jsonl_anchor(binding.start_anchor, data[batch.floor - low :]) != batch.seal_anchor:
        failures.append(BindingFailure("seal_anchor"))
    failures.extend(
        failure
        for locator in batch.locators
        if (failure := _locator_failure(file, data, low, locator, binding)) is not None
    )
    if not failures:
        failures.extend(_body_failures(file, binding, load_sent=load_sent))
    return BindingCheck(tuple(failures))


class _Snapshot(RecordFile):
    def __init__(self, data: bytes, low: int, source: RecordFile | None) -> None:
        super().__init__(Path(os.devnull))
        self._source = source
        self._data = data
        self._low = low

    @override
    def _sealed_bytes(self, low: int, end: int) -> bytes:
        return self._read(low, end)

    @override
    def _read(self, low: int, end: int) -> bytes:
        return self._data[max(low, self._low) - self._low : max(end, self._low) - self._low]

    @override
    def enrich_sealed_rows(self, block: Block) -> Block:
        return block if self._source is None else self._source.enrich_sealed_rows(block)

    @override
    def watch_signature(self) -> tuple[int, ...] | None:
        if self._source is None:
            return (self._low, len(self._data))
        return self._source.watch_signature()

    @override
    def size(self) -> int:
        return self._low + len(self._data)


def _body_failures(
    file: RecordFile, binding: StoredBinding, *, load_sent: LoadSent
) -> tuple[BindingFailure, ...]:
    batch = binding.batch
    try:
        items = read_sealed_record_bodies(
            file,
            batch,
            start_anchor=binding.start_anchor,
            policy=ReplyPolicy(explicit_visibility=False, delivery_mode="naive"),
            render_tool=format_tool_use,
            load_sent=load_sent,
            unread=UnreadRows(),
        )
    except RecordReadBudgetError:
        return (BindingFailure("over_budget"),)
    return tuple(BindingFailure("body", row.seq) for row in batch.locators if row.seq not in items)


def _locator_failure(
    file: RecordFile, data: bytes, low: int, locator: RecordBodyLocator, binding: StoredBinding
) -> BindingFailure | None:
    start, end = locator.start - low, locator.end - low
    if start < 0 or end > len(data):
        return BindingFailure("boundary", locator.seq)
    if (locator.start > 0 and data[start - 1 : start] != b"\n") or data[end - 1 : end] != b"\n":
        return BindingFailure("boundary", locator.seq)
    try:
        span = file.sealed_rows(locator.start, locator.end)
    except RecordReadBudgetError:
        return BindingFailure("over_budget", locator.seq)
    if (
        span is None
        or len(span.rows) != 1
        or (span.rows[0].offset, span.rows[0].end) != (locator.start, locator.end)
    ):
        return BindingFailure("anchor", locator.seq)
    row = span.rows[0].row
    batch = binding.batch
    if (
        batch.harness == "claude_code"
        and row.get("sessionId", batch.session_id) != batch.session_id
    ):
        return BindingFailure("wrong_record", locator.seq)
    if anchor_digest(row) != locator.anchor:
        return BindingFailure("anchor", locator.seq)
    return None
