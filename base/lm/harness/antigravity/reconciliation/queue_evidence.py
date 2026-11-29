from __future__ import annotations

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
from base.lm.harness.session.evidence.record import json_object, read_bytes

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
    message_path = directory / f"{message_id}.json"
    index_path = directory / "read.json"
    observed = _queue_bytes(message_path, index_path, max_bytes)
    if isinstance(observed, Indeterminate):
        return ReconciledInput(attempt, "unknown", observed)
    message, index = observed
    try:
        payload = json_object(message).get("stepPayload")
        delivered = str(message_id) in json_object(index)
        key = client_message_id(payload) if isinstance(payload, str) else None
    except (ValueError, AgyInterfaceError, RecursionError):
        return ReconciledInput(attempt, "unknown", Indeterminate("unreadable"))
    if key is None or key != attempt.input_key:
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    attribution = VerifiedInputBinding("provider_key", key, f"agy:queue:{message_id}")
    if delivered:
        return ReconciledInput(attempt, "in_context", Indeterminate("ambiguous"), attribution)
    adoption = PersistedUndelivered(attempt, attribution)
    return ReconciledInput(
        attempt, "persisted_undelivered", Indeterminate("ambiguous"), attribution, adoption
    )


def _queue_bytes(
    message_path: Path, index_path: Path, max_bytes: int
) -> tuple[bytes, bytes] | Indeterminate:
    try:
        before = (message_path.stat(), index_path.stat())
        message = read_bytes(message_path, max_bytes)
        if isinstance(message, Indeterminate):
            return message
        index = read_bytes(index_path, max_bytes - len(message))
        if isinstance(index, Indeterminate):
            return index
        after = (message_path.stat(), index_path.stat())
    except OSError:
        return Indeterminate("unreadable")
    if any(
        (a.st_dev, a.st_ino, a.st_size, a.st_mtime_ns, a.st_ctime_ns)
        != (b.st_dev, b.st_ino, b.st_size, b.st_mtime_ns, b.st_ctime_ns)
        for a, b in zip(before, after, strict=True)
    ):
        return Indeterminate("source_changed")
    return message, index
