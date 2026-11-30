from __future__ import annotations

from dataclasses import dataclass
from os import fsencode, scandir
from pathlib import Path
from uuid import UUID

from base.lm.harness.antigravity.reconciliation.payload import client_message_id
from base.lm.harness.antigravity.trajectory import AgyInterfaceError
from base.lm.harness.session.evidence.model import (
    Indeterminate,
    InputAttempt,
    PersistedUndelivered,
    ReconciledInput,
    VerifiedInputBinding,
)
from base.lm.harness.session.evidence.record import file_signature, json_object, read_bytes

# meiva:link base/lm/harness/docs/input-output-evidence.md


def inspect_antigravity_queue(
    directory: Path, message_id: UUID, attempt: InputAttempt, *, max_bytes: int
) -> ReconciledInput:
    if (
        directory.name != "messages"
        or directory.parent.name != ".system_generated"
        or directory.parent.parent.name != attempt.binding.session
    ):
        return ReconciledInput(attempt, "unknown", Indeterminate("source_changed"))
    key = attempt.input_key
    delivered = _delivery(directory, message_id, key, max_bytes)
    if isinstance(delivered, Indeterminate):
        return ReconciledInput(attempt, "unknown", delivered)
    attribution = VerifiedInputBinding("provider_key", key, f"agy:queue:{message_id}")
    if delivered:
        return ReconciledInput(attempt, "in_context", Indeterminate("ambiguous"), attribution)
    adoption = PersistedUndelivered(attempt, attribution)
    return ReconciledInput(
        attempt, "persisted_undelivered", Indeterminate("ambiguous"), attribution, adoption
    )


@dataclass(frozen=True, slots=True)
class QueueReceipt:
    message_id: str
    delivered: bool


def _delivery(directory: Path, message_id: UUID, key: str, budget: int) -> bool | Indeterminate:
    try:
        receipts = queue_snapshot(directory, max_bytes=budget)
    except (OSError, ValueError, AgyInterfaceError, RecursionError):
        return Indeterminate("unreadable")
    if isinstance(receipts, Indeterminate):
        return receipts
    receipt = receipts.get(key)
    if receipt is None or receipt.message_id != str(message_id):
        return Indeterminate("ambiguous")
    return receipt.delivered


def queue_snapshot(directory: Path, *, max_bytes: int) -> dict[str, QueueReceipt] | Indeterminate:
    budget = max_bytes
    index_path = directory / "read.json"
    paths = {
        directory: file_signature(directory.stat()),
        index_path: file_signature(index_path.stat()),
    }
    with scandir(directory) as entries:
        for entry in entries:
            budget -= len(fsencode(entry.name))
            if budget <= 0:
                return Indeterminate("over_budget")
            path = directory / entry.name
            if path.suffix == ".json" and path != index_path:
                paths[path] = file_signature(entry.stat())
    index = read_bytes(index_path, budget)
    if isinstance(index, Indeterminate):
        return index
    delivered = json_object(index)
    if any(directory / f"{stem}.json" not in paths for stem in delivered):
        return Indeterminate("ambiguous")
    budget -= len(index)
    receipts = _read_unique_receipts(
        paths.keys() - {directory, index_path}, delivered, directory.parent.parent.name, budget
    )
    if isinstance(receipts, Indeterminate):
        return receipts
    if any(file_signature(path.stat()) != signature for path, signature in paths.items()):
        return Indeterminate("source_changed")
    return receipts


def _read_unique_receipts(
    paths: set[Path], delivered: dict[str, object], session: str, budget: int
) -> dict[str, QueueReceipt] | Indeterminate:
    matches: dict[str, list[QueueReceipt]] = {}
    for path in paths:
        message = read_bytes(path, budget)
        if isinstance(message, Indeterminate):
            return message
        budget -= len(message)
        key = _message_key(message, session, path.stem)
        if key is not None:
            matches.setdefault(key, []).append(QueueReceipt(path.stem, path.stem in delivered))
    return {key: receipts[0] for key, receipts in matches.items() if len(receipts) == 1}


def _message_key(message: bytes, session: str, message_id: str) -> str | None:
    try:
        fields = json_object(message)
    except ValueError as exc:
        raise AgyInterfaceError("a queued message has no stepPayload") from exc
    payload = fields.get("stepPayload")
    sender = fields.get("sender")
    if isinstance(payload, str):
        key = client_message_id(payload)
        if (
            sender != "user"
            or fields.get("recipient") != session
            or fields.get("id") != message_id
            or not _valid_message_id(message_id)
        ):
            raise AgyInterfaceError("Inconsistent queued user message identity")
        return key
    if (
        "stepPayload" not in fields
        and isinstance(fields.get("content"), str)
        and isinstance(sender, str)
        and sender
        and sender != "user"
    ):
        return None
    raise AgyInterfaceError("a queued message has no stepPayload")


def _valid_message_id(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False
