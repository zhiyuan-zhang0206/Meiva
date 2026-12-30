from __future__ import annotations

import fcntl
import hashlib
import json
import os
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.harness.arp.events import InputLost, InputRejected
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.transcript.text import ROW_KEY as ROW_KEY
from base.lm.harness.antigravity.transcript.text import (
    legacy_marker_digest,
    request_body,
)
from base.lm.harness.session.transcript.record_file import (
    FileRow,
    RecordFile,
    RecordReadBudgetError,
)

LEDGER_NAME = "meiva-inputs.jsonl"
RECORD_NAMES = ("transcript_full.jsonl", "transcript.jsonl")
MAX_SCAN_BYTES = 4 * 1024 * 1024
_MEDIA_BLOCK_TYPES = frozenset({"image", "audio", "resource"})


@dataclass(frozen=True, slots=True)
class SentInput:
    key: str
    min_offset: int
    text_sha256: str
    image_count: int
    media_count: int | None = None

    @property
    def expected_media_count(self) -> int:
        return self.image_count if self.media_count is None else self.media_count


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


@dataclass(frozen=True, slots=True)
class Ledger:
    sent: tuple[SentInput, ...] = ()
    bound: Mapping[int, str] = field(default_factory=dict[int, str])
    dropped: tuple[str, ...] = ()
    bindings: tuple[BoundInput, ...] = ()

    def bound_entries(self) -> tuple[BoundInput, ...]:
        return self.bindings or tuple(BoundInput(key, offset) for offset, key in self.bound.items())


def inputs_path(record: Path) -> Path:
    return record.with_name(LEDGER_NAME)


def inputs_path_for(home: Path, conversation_id: str) -> Path:
    return (
        home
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


def _canonical_input_text(text: str) -> str:
    # agy can omit invisible characters from USER_INPUT while preserving the submitted prompt.
    return "".join(
        char
        for char in text
        if unicodedata.category(char) != "Cf"
        and (char in "\t\n\r" or (ord(char) >= 32 and char != "\x7f"))
    ).strip()


def prompt_text_sha256(blocks: Sequence[Mapping[str, object]]) -> str:
    parts: list[str] = []
    for block in blocks:
        if block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return text_sha256(_canonical_input_text("".join(parts)))


def prompt_image_count(blocks: Sequence[Mapping[str, object]]) -> int:
    return sum(1 for block in blocks if block.get("type") == "image")


def prompt_media_count(blocks: Sequence[Mapping[str, object]]) -> int:
    return sum(1 for block in blocks if block.get("type") in _MEDIA_BLOCK_TYPES)


def load_ledger(path: Path, *, max_bytes: int | None = None) -> Ledger:
    try:
        text = _ledger_text(path, max_bytes)
    except FileNotFoundError:
        return Ledger()
    sent: list[SentInput] = []
    bound: dict[tuple[str, int], BoundInput] = {}
    dropped: list[str] = []
    # A line without its newline is a write that did not finish, so it is not an entry.
    for number, line in enumerate(text.split("\n")[:-1], start=1):
        if line.strip():
            _read_line(path, number, object_of(json.loads, line), sent, bound, dropped)
    entries = tuple(bound.values())
    return Ledger(
        tuple(sent),
        {item.offset: item.key for item in entries},
        tuple(dropped),
        entries,
    )


def _file_signature(path: Path) -> tuple[int, int, int]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (0, 0, 0)
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def input_ledger_signature(path: Path) -> tuple[int, ...]:
    return _file_signature(path)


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


def _decode_sent_entry(key: str, row: Mapping[str, object]) -> SentInput | None:
    digest = row.get("text_sha256")
    floor = _count(row.get("min_offset"))
    images = _count(row.get("image_count"))
    if not isinstance(digest, str) or floor is None or images is None:
        return None
    raw_media = row.get("media_count")
    if raw_media is None:
        return SentInput(key, floor, digest, images, None)
    media = _count(raw_media)
    if media is None or media < images:
        return None
    return SentInput(key, floor, digest, images, media)


def decode_ledger_entry(row: object) -> InputLedgerEntry | None:
    if not is_object_dict(row):
        return None
    kind, key = row.get("kind"), row.get("key")
    if not isinstance(key, str):
        return None
    match kind:
        case "sent":
            return _decode_sent_entry(key, row)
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
            # A crash or a full disk can cut a write off. The next entry must not join what is left.
            _ = handle.truncate(RecordFile(path).complete_end())
            _ = handle.write(data.encode())
            handle.flush()
            os.fsync(handle.fileno())


def record_sent_input(
    path: Path,
    *,
    key: str,
    min_offset: int,
    text_sha256: str,
    image_count: int,
    media_count: int | None = None,
) -> None:
    line: dict[str, object] = {
        "kind": "sent",
        "key": key,
        "min_offset": min_offset,
        "text_sha256": text_sha256,
        "image_count": image_count,
    }
    if media_count is not None:
        line["media_count"] = media_count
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
    if home is None or conversation_id is None or not isinstance(event, (InputLost, InputRejected)):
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
    blocked: set[int] = set()
    bound = verified_bound_inputs(found, ledger, blocked=blocked)
    return resolve_unbound(found, bound, unbound, blocked=blocked)


def input_row_digest(row: Mapping[str, object]) -> str:
    raw = {key: value for key, value in row.items() if key != ROW_KEY}
    return text_sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")))


@dataclass(frozen=True, slots=True)
class RowProof:
    row_digest: str
    signature: tuple[str, int | None] | None


def row_proof(row: Mapping[str, object]) -> RowProof:
    return RowProof(input_row_digest(row), answer_signature(row))


def _bound_proof_matches(
    entry: BoundInput, proof: RowProof, sent: Mapping[str, list[SentInput]]
) -> bool:
    if entry.row_digest is not None:
        return proof.row_digest == entry.row_digest
    return any(
        item.min_offset <= entry.offset and matches_answer(proof.signature, item)
        for item in sent.get(entry.key, ())
    )


def _bound_row_matches(
    entry: BoundInput, row: Mapping[str, object], sent: Mapping[str, list[SentInput]]
) -> bool:
    if entry.row_digest is not None:
        return input_row_digest(row) == entry.row_digest
    return any(
        item.min_offset <= entry.offset and answers(row, item) for item in sent.get(entry.key, ())
    )


def _group_sent(ledger: Ledger) -> dict[str, list[SentInput]]:
    sent: dict[str, list[SentInput]] = {}
    for item in ledger.sent:
        sent.setdefault(item.key, []).append(item)
    return sent


def _finalize_claims(
    claimed: dict[int, set[str]], withheld: set[int], blocked: set[int] | None
) -> dict[int, str]:
    withheld.update(offset for offset, keys in claimed.items() if len(keys) != 1)
    if blocked is not None:
        blocked.update(withheld)
    return {offset: next(iter(keys)) for offset, keys in claimed.items() if offset not in withheld}


def verified_bound_inputs(
    rows: Sequence[tuple[int, Mapping[str, object]]],
    ledger: Ledger,
    *,
    blocked: set[int] | None = None,
) -> dict[int, str]:
    if not rows or not ledger.bound:
        return {}
    rows_by_offset = dict(rows)
    sent = _group_sent(ledger)
    claimed: dict[int, set[str]] = {}
    withheld: set[int] = set()
    for entry in ledger.bound_entries():
        row = rows_by_offset.get(entry.offset)
        if row is None:
            continue
        if not _bound_row_matches(entry, row, sent):
            withheld.add(entry.offset)
            continue
        claimed.setdefault(entry.offset, set()).add(entry.key)
    return _finalize_claims(claimed, withheld, blocked)


def verified_bound_proofs(
    proofs: Mapping[int, RowProof],
    ledger: Ledger,
    *,
    blocked: set[int] | None = None,
) -> dict[int, str]:
    if not proofs or not ledger.bound:
        return {}
    sent = _group_sent(ledger)
    claimed: dict[int, set[str]] = {}
    withheld: set[int] = set()
    for entry in ledger.bound_entries():
        proof = proofs.get(entry.offset)
        if proof is None:
            continue
        if not _bound_proof_matches(entry, proof, sent):
            withheld.add(entry.offset)
            continue
        claimed.setdefault(entry.offset, set()).add(entry.key)
    return _finalize_claims(claimed, withheld, blocked)


def fresh_bindings_from_digests(
    path: Path,
    resolved: Mapping[int, str],
    digests: Mapping[int, str],
    ledger: Ledger,
) -> FreshInputBindings | None:
    already_bound = {item.key for item in ledger.bound_entries()}
    fresh = {
        offset: BoundInput(key, offset, digests[offset])
        for offset, key in resolved.items()
        if key not in already_bound
    }
    return (path, fresh) if fresh else None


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


def resolve_unbound_signatures(
    signatures: Sequence[tuple[int, tuple[str, int | None] | None]],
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
    filtered = (
        [(offset, sig) for offset, sig in signatures if offset not in blocked]
        if blocked is not None
        else signatures
    )
    for sent in unbound:
        for offset, signature in filtered:
            checks += 1
            if max_checks is not None and checks > max_checks:
                raise RecordReadBudgetError("The input ledger exceeds the quote match budget")
            if (
                offset >= sent.min_offset
                and offset not in resolved
                and matches_answer(signature, sent)
            ):
                resolved[offset] = sent.key
                break
    return resolved


def resolve_unbound(
    rows: Sequence[tuple[int, Mapping[str, object]]],
    bound: Mapping[int, str],
    unbound: Sequence[SentInput],
    *,
    max_checks: int | None = None,
    blocked: set[int] | None = None,
) -> dict[int, str]:
    if not unbound:
        return dict(bound)
    signatures = [
        (offset, answer_signature(row))
        for offset, row in rows
        if blocked is None or offset not in blocked
    ]
    return resolve_unbound_signatures(signatures, bound, unbound, max_checks=max_checks)


def answers(row: Mapping[str, object], sent: SentInput) -> bool:
    return matches_answer(answer_signature(row), sent)


def matches_answer(signature: tuple[str, int | None] | None, sent: SentInput) -> bool:
    if signature is None:
        return False
    digest, media = signature
    return digest == sent.text_sha256 and (media is None or media == sent.expected_media_count)


def answer_signature(row: Mapping[str, object]) -> tuple[str, int | None] | None:
    content = row.get("content")
    if row.get("type") != "USER_INPUT" or not isinstance(content, str):
        return None
    body = request_body(content)
    if body is None or legacy_marker_digest(content) is not None:
        return None
    body = _canonical_input_text(body)
    media = row.get("media")
    return text_sha256(body), None if body else len(media) if is_object_list(media) else 0


def _with_row_key(row: Mapping[str, object], key: str | None) -> dict[str, object]:
    if key is not None:
        if is_object_dict(row) and row.get(ROW_KEY) == key:
            return row
        return {**row, ROW_KEY: key}
    if is_object_dict(row) and ROW_KEY not in row:
        return row
    return {k: v for k, v in row.items() if k != ROW_KEY}


def bind_inputs(
    record: Path, records: Sequence[FileRow]
) -> tuple[list[dict[str, object]], FreshInputBindings | None]:
    path = inputs_path(record)
    ledger = load_ledger(path)
    resolved = resolve_inputs(((record.offset, record.row) for record in records), ledger)
    rows = [_with_row_key(record.row, resolved.get(record.offset)) for record in records]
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


_PLANNER_STARTED_STATUSES = frozenset({"DONE", "GENERATING", "RUNNING"})


def _verified_user_input_key(
    row: Mapping[str, object],
    wanted: Collection[str],
    by_digest: Mapping[str, str],
) -> str | None:
    if row.get("type") != "USER_INPUT" or row.get("status") != "DONE":
        return None
    bound = row.get(ROW_KEY)
    if isinstance(bound, str):
        return bound if bound in wanted else None
    content = row.get("content")
    if isinstance(content, str):
        return by_digest.get(legacy_marker_digest(content) or "")
    return None


def verified_received_keys(rows: Iterable[Mapping[str, object]], keys: Sequence[str]) -> set[str]:
    wanted = set(keys)
    by_digest = {text_sha256(key): key for key in keys}
    return {
        key for row in rows if (key := _verified_user_input_key(row, wanted, by_digest)) is not None
    }


def verified_context_keys(
    rows: Sequence[Mapping[str, object]],
    keys: Sequence[str],
    *,
    model_output_keys: Collection[str] = (),
) -> tuple[str, ...]:
    """The inputs that the model has taken, in the order of the record."""
    wanted = set(keys)
    output_proven = set(model_output_keys)
    by_digest = {text_sha256(key): key for key in keys}
    found: list[str] = []
    saw_planner_after = False
    for row in reversed(rows):
        if row.get("type") == "PLANNER_RESPONSE":
            if row.get("status") in _PLANNER_STARTED_STATUSES:
                saw_planner_after = True
            continue
        key = _verified_user_input_key(row, wanted, by_digest)
        if key is not None and (saw_planner_after or key in output_proven):
            found.append(key)
    return tuple(dict.fromkeys(reversed(found)))


def log_prompt(
    home: Path | None, conversation_id: str | None, key: str, blocks: Sequence[Mapping[str, object]]
) -> None:
    if conversation_id is None:
        raise RuntimeError("an input is sent before the conversation has an id")
    if home is None:
        raise RuntimeError("an input is sent before the provider home is known")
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
        media_count=prompt_media_count(blocks),
    )
