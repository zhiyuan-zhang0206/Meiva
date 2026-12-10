from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.host.atomic_io import write_text_atomic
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
from base.log import logger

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
    row_digest: str | None = None


@dataclass(frozen=True, slots=True)
class DroppedInput:
    key: str


type InputLedgerEntry = SentInput | BoundInput | DroppedInput
type FreshInputBindings = tuple[Path, Mapping[int, BoundInput]]
type InputBindingRef = tuple[str, int]


@dataclass(frozen=True, slots=True)
class Ledger:
    sent: tuple[SentInput, ...] = ()
    bound: Mapping[int, str] = field(default_factory=dict[int, str])
    dropped: tuple[str, ...] = ()
    bindings: tuple[BoundInput, ...] = ()
    unproven: frozenset[InputBindingRef] = frozenset()

    def bound_entries(self) -> tuple[BoundInput, ...]:
        return self.bindings or tuple(BoundInput(key, offset) for offset, key in self.bound.items())

    def unproven_keys(self) -> frozenset[str]:
        return frozenset(key for key, _ in self.unproven)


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
    bound: dict[tuple[str, int], BoundInput] = {}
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
    entries = tuple(bound.values())
    return Ledger(
        tuple(sent),
        {item.offset: item.key for item in entries},
        tuple(dropped),
        entries,
        _read_unproven(path, max_bytes),
    )


def _unproven_path(path: Path) -> Path:
    return path.with_suffix(".unproven.json")


def _file_signature(path: Path) -> tuple[int, int, int]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (0, 0, 0)
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def input_ledger_signature(path: Path) -> tuple[int, ...]:
    return (*_file_signature(path), *_file_signature(_unproven_path(path)))


def _read_unproven(path: Path, max_bytes: int | None) -> frozenset[InputBindingRef]:
    try:
        raw = object_of(json.loads, _ledger_text(_unproven_path(path), max_bytes))
    except FileNotFoundError:
        return frozenset()
    if not is_object_list(raw):
        raise ValueError("invalid Antigravity input revocation file")
    return frozenset(_unproven_ref(item) for item in raw)


def _unproven_ref(item: object) -> InputBindingRef:
    if not is_object_list(item) or len(item) != 2:
        raise ValueError("invalid Antigravity input revocation")
    key, offset = item
    if not isinstance(key, str) or (position := _count(offset)) is None:
        raise ValueError("invalid Antigravity input revocation coordinates")
    return key, position


def record_unproven_inputs(path: Path, entries: Sequence[InputBindingRef]) -> int:
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ledger = load_ledger(path)
        legacy = {
            (item.key, item.offset) for item in ledger.bound_entries() if item.row_digest is None
        }
        remembered = ledger.unproven | legacy.intersection(entries)
        if remembered != ledger.unproven:
            write_text_atomic(
                _unproven_path(path),
                json.dumps(sorted(remembered), separators=(",", ":")) + "\n",
                mode=0o600,
                sync_parent=True,
            )
        return len(remembered) - len(ledger.unproven)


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
    bound: dict[tuple[str, int], BoundInput],
    dropped: list[str],
) -> None:
    match decode_ledger_entry(row):
        case SentInput() as item:
            sent.append(item)
        case BoundInput(key, offset) as item:
            bound[(key, offset)] = item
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
            proof = row.get("row_digest")
            if offset is not None and (
                proof is None or (isinstance(proof, str) and len(proof) == 64)
            ):
                return BoundInput(key, offset, proof)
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


def record_bound_inputs(path: Path, bindings: Mapping[int, str | BoundInput]) -> None:
    entries = tuple(
        BoundInput(binding, offset) if isinstance(binding, str) else binding
        for offset, binding in bindings.items()
    )

    def new_entries(ledger: Ledger) -> list[Mapping[str, object]]:
        seen = set(ledger.bound_entries())
        return [
            {"kind": "bound", "offset": item.offset, "key": item.key, "row_digest": item.row_digest}
            for item in entries
            if item not in seen
        ]

    _append(path, new_entries)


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
    unconsumed = Counter(item.key for item in ledger.bound_entries()) + Counter(ledger.dropped)
    unbound: list[SentInput] = []
    unproven = ledger.unproven_keys()
    for sent in ledger.sent:
        if sent.key in unproven:
            continue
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
    blocked: set[int] = set()
    bound = verified_bound_inputs(found, ledger, blocked=blocked)
    return resolve_unbound(found, bound, unbound, blocked=blocked)


def input_row_digest(row: Mapping[str, object]) -> str:
    raw = {key: value for key, value in row.items() if key not in (ROW_KEY, "meiva_reasoning_ms")}
    return text_sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")))


@dataclass(frozen=True, slots=True)
class _InputRows:
    by_digest: dict[str, list[int]]
    by_text: dict[str, list[tuple[int, tuple[str, int | None]]]]

    @classmethod
    def index(cls, rows: Sequence[tuple[int, Mapping[str, object]]]) -> _InputRows:
        digests: dict[str, list[int]] = {}
        texts: dict[str, list[tuple[int, tuple[str, int | None]]]] = {}
        for offset, row in rows:
            if (signature := _answer_signature(row)) is not None:
                digests.setdefault(input_row_digest(row), []).append(offset)
                texts.setdefault(signature[0], []).append((offset, signature))
        return cls(digests, texts)

    def digest_matches(self, digest: str, preferred: int) -> set[int]:
        matches = self.by_digest.get(digest, ())
        return {preferred} if preferred in matches else set(matches)

    def sent_matches(self, sent: Sequence[SentInput], moved: int | None) -> set[int]:
        return {
            offset
            for item in sent
            for offset, signature in self.by_text.get(item.text_sha256, ())
            if (offset == moved if moved is not None else offset >= item.min_offset)
            and _matches_answer(signature, item)
        }


@dataclass(frozen=True, slots=True)
class _BoundMatches:
    offsets: set[int]
    cover_proved: bool = True


def _bound_matches(
    indexed: _InputRows,
    binding: BoundInput,
    sent: Sequence[SentInput],
    relocated: Mapping[int, int | None],
    minimum: int,
) -> _BoundMatches:
    moved = relocated.get(binding.offset)
    if binding.row_digest is not None:
        if moved is None:
            return _BoundMatches(indexed.digest_matches(binding.row_digest, binding.offset))
        proven = moved in indexed.by_digest.get(binding.row_digest, ())
        return _BoundMatches({moved} if proven else set())
    eligible = [item for item in sent if item.min_offset <= binding.offset]
    matches = indexed.sent_matches(eligible, moved)
    covered = binding.offset not in relocated and all(
        item.min_offset >= minimum for item in eligible
    )
    return _BoundMatches(matches, moved is not None or covered)


def verified_bound_inputs(
    rows: Sequence[tuple[int, Mapping[str, object]]],
    ledger: Ledger,
    *,
    relocated: Mapping[int, int | None] | None = None,
    blocked: set[int] | None = None,
    minimum_covered: int = 0,
) -> dict[int, str]:
    if not rows or not ledger.bound:
        return {}
    claimed, withheld, rejected = _collect_binding_claims(
        rows, ledger, relocated or {}, minimum_covered
    )
    if blocked is not None:
        blocked.update(withheld)
    if rejected or withheld:
        logger.warning(
            "Antigravity input ledger contains an unproved bound record location",
            event="antigravity_input_binding_unproven",
        )
    return {offset: next(iter(keys)) for offset, keys in claimed.items() if offset not in withheld}


def _collect_binding_claims(
    rows: Sequence[tuple[int, Mapping[str, object]]],
    ledger: Ledger,
    relocated: Mapping[int, int | None],
    minimum: int,
) -> tuple[dict[int, set[str]], set[int], bool]:
    indexed = _InputRows.index(rows)
    sent: dict[str, list[SentInput]] = {}
    for item in ledger.sent:
        sent.setdefault(item.key, []).append(item)
    first = min(offset for offset, _ in rows)
    last = max(offset for offset, _ in rows)
    claimed: dict[int, set[str]] = {}
    withheld: set[int] = set()
    rejected = False
    for binding in ledger.bound_entries():
        if (binding.key, binding.offset) in ledger.unproven:
            continue
        match = _bound_matches(indexed, binding, sent.get(binding.key, ()), relocated, minimum)
        if match.cover_proved and len(match.offsets) == 1:
            claimed.setdefault(next(iter(match.offsets)), set()).add(binding.key)
        else:
            withheld.update(match.offsets)
            rejected = rejected or first <= binding.offset <= last
    withheld.update(offset for offset, keys in claimed.items() if len(keys) != 1)
    return claimed, withheld, rejected


def fresh_input_bindings(
    path: Path, rows: Sequence[FileRow], resolved: Mapping[int, str], ledger: Ledger
) -> FreshInputBindings | None:
    already_bound = {item.key for item in ledger.bound_entries()}
    fresh = {
        row.offset: BoundInput(key, row.offset, input_row_digest(row.row))
        for row in rows
        if (key := resolved.get(row.offset)) is not None and key not in already_bound
    }
    return (path, fresh) if fresh else None


def resolve_unbound(
    rows: Sequence[tuple[int, Mapping[str, object]]],
    bound: Mapping[int, str],
    unbound: Sequence[SentInput],
    *,
    max_checks: int | None = None,
    blocked: set[int] | None = None,
) -> dict[int, str]:
    resolved = dict(bound)
    if not unbound:
        return resolved
    checks = 0
    signatures = [
        (offset, _answer_signature(row))
        for offset, row in rows
        if blocked is None or offset not in blocked
    ]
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
) -> tuple[list[dict[str, object]], FreshInputBindings | None]:
    path = inputs_path(record)
    ledger = load_ledger(path)
    resolved = resolve_inputs(((record.offset, record.row) for record in records), ledger)
    rows = [
        {**record.row, ROW_KEY: resolved[record.offset]}
        if record.offset in resolved
        else {k: v for k, v in record.row.items() if k != ROW_KEY}
        for record in records
    ]
    return rows, fresh_input_bindings(path, records, resolved, ledger)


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


def observe_inputs(
    rows: Iterable[Mapping[str, object]],
    fresh: FreshInputBindings | None,
    keys: Sequence[str],
) -> set[str]:
    if fresh is not None:
        record_bound_inputs(*fresh)
    return legacy_received_keys(rows, keys)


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
