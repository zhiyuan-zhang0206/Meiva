from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.harness_binaries import resolve_user_home
from base.lm.harness.antigravity.transcript.text import legacy_marker_digest, request_body
from base.lm.harness.events import InputLost, InputRejected
from base.lm.harness.session.transcript.record_file import (
    FileRow,
    RecordFile,
    RecordReadBudgetError,
)

ROW_KEY = "meiva_input_key"
LEDGER_NAME = "meiva-inputs.jsonl"
RECORD_NAMES = ("transcript_full.jsonl", "transcript.jsonl")
MAX_SCAN_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SentInput:
    key: str
    min_offset: int
    text_sha256: str
    image_count: int


@dataclass(frozen=True, slots=True)
class BoundInput:
    key: str
    offset: int


@dataclass(frozen=True, slots=True)
class DroppedInput:
    key: str


type InputLedgerEntry = SentInput | BoundInput | DroppedInput


@dataclass(frozen=True, slots=True)
class Ledger:
    sent: tuple[SentInput, ...] = ()
    bound: Mapping[int, str] = field(default_factory=dict[int, str])
    dropped: tuple[str, ...] = ()


def inputs_path(record: Path) -> Path:
    return record.with_name(LEDGER_NAME)


def inputs_path_for(home: Path | None, conversation_id: str) -> Path:
    return (
        resolve_user_home(home)
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / LEDGER_NAME
    )


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_text_sha256(blocks: Sequence[Mapping[str, str]]) -> str:
    return text_sha256(
        "".join(block["text"] for block in blocks if block["type"] == "text").strip()
    )


def prompt_image_count(blocks: Sequence[Mapping[str, str]]) -> int:
    return sum(1 for block in blocks if block["type"] == "image")


def load_ledger(path: Path, *, max_bytes: int | None = None) -> Ledger:
    try:
        text = _ledger_text(path, max_bytes)
    except FileNotFoundError:
        return Ledger()
    lines = text.split("\n")
    unterminated = len(lines) if text and not text.endswith("\n") else None
    sent: list[SentInput] = []
    bound: dict[int, str] = {}
    dropped: list[str] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            row = object_of(json.loads, line)
        except json.JSONDecodeError:
            if number == unterminated:
                continue
            raise
        _read_line(path, number, row, sent, bound, dropped)
    return Ledger(tuple(sent), bound, tuple(dropped))


def _ledger_text(path: Path, max_bytes: int | None) -> str:
    if max_bytes is None:
        return path.read_text()
    with path.open("rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise RecordReadBudgetError("The input ledger exceeds the quote byte budget")
    return data.decode()


def _read_line(
    path: Path,
    number: int,
    row: object,
    sent: list[SentInput],
    bound: dict[int, str],
    dropped: list[str],
) -> None:
    match decode_ledger_entry(row):
        case SentInput() as item:
            sent.append(item)
        case BoundInput(key, offset):
            bound[offset] = key
        case DroppedInput(key):
            dropped.append(key)
        case None:
            raise ValueError(f"{path}:{number}: an input ledger line of an unexpected shape")


def decode_ledger_entry(row: object) -> InputLedgerEntry | None:
    if not is_object_dict(row):
        return None
    kind, key = row.get("kind"), row.get("key")
    if not isinstance(key, str):
        return None
    match kind:
        case "sent":
            digest = row.get("text_sha256")
            floor = _count(row.get("min_offset"))
            images = _count(row.get("image_count"))
            if isinstance(digest, str) and floor is not None and images is not None:
                return SentInput(key, floor, digest, images)
        case "bound":
            offset = _count(row.get("offset"))
            if offset is not None:
                return BoundInput(key, offset)
        case "dropped":
            return DroppedInput(key)
        case _:
            return None
    return None


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _append(path: Path, build: Callable[[Ledger], Sequence[Mapping[str, object]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = build(load_ledger(path))
        if not lines:
            return
        data = "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines)
        with path.open("ab") as handle:
            handle.write(data.encode())
            handle.flush()
            os.fsync(handle.fileno())


def record_sent_input(
    path: Path, *, key: str, min_offset: int, text_sha256: str, image_count: int
) -> None:
    line = {
        "kind": "sent",
        "key": key,
        "min_offset": min_offset,
        "text_sha256": text_sha256,
        "image_count": image_count,
    }
    _append(path, lambda _ledger: [line])


def record_bound_inputs(path: Path, bindings: Mapping[int, str]) -> None:
    _append(
        path,
        lambda ledger: [
            {"kind": "bound", "offset": offset, "key": key}
            for offset, key in bindings.items()
            if ledger.bound.get(offset) != key
        ],
    )


def drop_input(home: Path | None, conversation_id: str | None, event: object) -> None:
    if conversation_id is None or not isinstance(event, (InputLost, InputRejected)):
        return
    _append(
        inputs_path_for(home, conversation_id),
        lambda ledger: (
            [{"kind": "dropped", "key": event.key}]
            if any(sent.key == event.key for sent in unbound_inputs(ledger))
            else []
        ),
    )


def unbound_inputs(ledger: Ledger) -> list[SentInput]:
    unconsumed = Counter(ledger.bound.values()) + Counter(ledger.dropped)
    unbound: list[SentInput] = []
    for sent in ledger.sent:
        if unconsumed[sent.key] > 0:
            unconsumed[sent.key] -= 1
        else:
            unbound.append(sent)
    return unbound


def resolve_inputs(
    rows: Iterable[tuple[int, Mapping[str, object]]],
    ledger: Ledger,
    scan_bytes: int = MAX_SCAN_BYTES,
) -> dict[int, str]:
    found = list(rows)
    floor = max((offset for offset, _row in found), default=0) - scan_bytes
    unbound = [sent for sent in unbound_inputs(ledger) if sent.min_offset >= floor]
    return resolve_unbound(found, ledger.bound, unbound)


def resolve_unbound(
    rows: Sequence[tuple[int, Mapping[str, object]]],
    bound: Mapping[int, str],
    unbound: Sequence[SentInput],
    *,
    max_checks: int | None = None,
) -> dict[int, str]:
    resolved = dict(bound)
    if not unbound:
        return resolved
    checks = 0
    signatures = [(offset, _answer_signature(row)) for offset, row in rows]
    for sent in unbound:
        for offset, signature in signatures:
            checks += 1
            if max_checks is not None and checks > max_checks:
                raise RecordReadBudgetError("The input ledger exceeds the quote match budget")
            if (
                offset >= sent.min_offset
                and offset not in resolved
                and _matches_answer(signature, sent)
            ):
                resolved[offset] = sent.key
                break
    return resolved


def answers(row: Mapping[str, object], sent: SentInput) -> bool:
    return _matches_answer(_answer_signature(row), sent)


def matching_pending_inputs(row: FileRow, unbound: Sequence[SentInput]) -> list[SentInput]:
    signature = _answer_signature(row.row)
    return [
        sent
        for sent in unbound
        if sent.min_offset <= row.offset and _matches_answer(signature, sent)
    ]


def _matches_answer(signature: tuple[str, int | None] | None, sent: SentInput) -> bool:
    if signature is None:
        return False
    digest, images = signature
    return digest == sent.text_sha256 and (images is None or images == sent.image_count)


def _answer_signature(row: Mapping[str, object]) -> tuple[str, int | None] | None:
    content = row.get("content")
    if row.get("type") != "USER_INPUT" or not isinstance(content, str):
        return None
    body = request_body(content)
    if body is None or legacy_marker_digest(content) is not None:
        return None
    media = row.get("media")
    return text_sha256(body), None if body else len(media) if is_object_list(media) else 0


def bind_inputs(
    record: Path, records: Sequence[FileRow]
) -> tuple[list[dict[str, object]], tuple[Path, dict[int, str]] | None]:
    path = inputs_path(record)
    ledger = load_ledger(path)
    resolved = resolve_inputs(((record.offset, record.row) for record in records), ledger)
    rows = [
        {**record.row, ROW_KEY: resolved[record.offset]}
        if record.offset in resolved
        else {k: v for k, v in record.row.items() if k != ROW_KEY}
        for record in records
    ]
    fresh = {o: k for o, k in resolved.items() if o not in ledger.bound}
    return rows, (path, fresh) if fresh else None


def row_input_key(row: Mapping[str, object], keys: Sequence[str]) -> str | None:
    bound, content = row.get(ROW_KEY), row.get("content")
    if isinstance(bound, str):
        return bound if bound in keys else None
    digest = legacy_marker_digest(content) if isinstance(content, str) else None
    if row.get("type") != "USER_INPUT" or digest is None:
        return None
    return next((key for key in keys if text_sha256(key) == digest), None)


def received_keys(rows: Iterable[Mapping[str, object]], keys: Sequence[str]) -> set[str]:
    return {key for row in rows if (key := row_input_key(row, keys)) is not None}


def legacy_received_keys(rows: Iterable[Mapping[str, object]], keys: Sequence[str]) -> set[str]:
    by_digest = {text_sha256(key): key for key in keys}
    found: set[str] = set()
    for row in rows:
        content = row.get("content")
        if row.get("type") == "USER_INPUT" and isinstance(content, str):
            key = by_digest.get(legacy_marker_digest(content) or "")
            if key is not None:
                found.add(key)
    return found


def verified_received_keys(rows: Iterable[Mapping[str, object]], keys: Sequence[str]) -> set[str]:
    wanted = set(keys)
    by_digest = {text_sha256(key): key for key in keys}
    found: set[str] = set()
    for row in rows:
        if row.get("type") != "USER_INPUT":
            continue
        bound = row.get(ROW_KEY)
        if isinstance(bound, str):
            if bound in wanted:
                found.add(bound)
            continue
        content = row.get("content")
        if isinstance(content, str):
            key = by_digest.get(legacy_marker_digest(content) or "")
            if key is not None:
                found.add(key)
    return found


def settle_inputs(
    rows: Iterable[Mapping[str, object]],
    fresh: tuple[Path, Mapping[int, str]] | None,
    keys: Sequence[str],
) -> set[str]:
    if fresh:
        record_bound_inputs(*fresh)
    return verified_received_keys(rows, keys)


def log_prompt(
    home: Path | None, conversation_id: str | None, key: str, blocks: Sequence[Mapping[str, str]]
) -> None:
    if conversation_id is None:
        raise RuntimeError("an input is sent before the conversation has an id")
    ledger = inputs_path_for(home, conversation_id)
    record = next(
        (ledger.with_name(name) for name in RECORD_NAMES if ledger.with_name(name).is_file()), None
    )
    record_sent_input(
        ledger,
        key=key,
        min_offset=0 if record is None else RecordFile(record).complete_end(),
        text_sha256=prompt_text_sha256(blocks),
        image_count=prompt_image_count(blocks),
    )
