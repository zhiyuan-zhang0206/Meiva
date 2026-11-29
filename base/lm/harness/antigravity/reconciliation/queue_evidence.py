from __future__ import annotations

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


def _delivery(directory: Path, message_id: UUID, key: str, budget: int) -> bool | Indeterminate:
    try:
        return _scan_queue(directory, str(message_id), key, budget)
    except (OSError, ValueError, AgyInterfaceError, RecursionError):
        return Indeterminate("unreadable")


def _scan_queue(directory: Path, message_id: str, key: str, budget: int) -> bool | Indeterminate:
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
    matches: list[str] = []
    for path in paths.keys() - {directory, index_path}:
        message = read_bytes(path, budget)
        if isinstance(message, Indeterminate):
            return message
        budget -= len(message)
        if _message_key(message, directory.parent.parent.name, path.stem) == key:
            matches.append(path.stem)
    if any(file_signature(path.stat()) != signature for path, signature in paths.items()):
        return Indeterminate("source_changed")
    if matches != [message_id]:
        return Indeterminate("ambiguous")
    return message_id in delivered


def _message_key(message: bytes, session: str, message_id: str) -> str | None:
    fields = json_object(message)
    payload = fields.get("stepPayload")
    sender = fields.get("sender")
    if isinstance(payload, str):
        if (
            sender != "user"
            or fields.get("recipient") != session
            or fields.get("id") != message_id
            or str(UUID(message_id)) != message_id
        ):
            raise ValueError("Inconsistent queued user message identity")
        return client_message_id(payload)
    if (
        "stepPayload" not in fields
        and isinstance(fields.get("content"), str)
        and isinstance(sender, str)
        and sender
        and sender != "user"
    ):
        return None
    raise ValueError("Malformed queued message")
