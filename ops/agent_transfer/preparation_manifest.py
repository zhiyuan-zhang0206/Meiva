# meiva:link gateway/agents/docs/agent-transfer.md

import base64
import binascii
import hashlib

from ops.agent_transfer.budget import WorkspaceTransferLimits, over_budget_error
from ops.agent_transfer.errors import WorkspaceTransferCorruptError
from ops.rpc_schemas.transfer import PreparationJournalFile, WorkspaceBundleManifest


def preparation_journal_bytes(entry: PreparationJournalFile) -> bytes:
    try:
        payload = base64.b64decode(entry.content_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise WorkspaceTransferCorruptError("invalid preparation journal encoding") from exc
    if hashlib.sha256(payload).hexdigest() != entry.sha256:
        raise WorkspaceTransferCorruptError("preparation journal digest does not match payload")
    return payload


def check_preparation_journal(
    manifest: WorkspaceBundleManifest, *, limits: WorkspaceTransferLimits
) -> None:
    seen: set[tuple[int, str]] = set()
    size = manifest.total_file_bytes
    for entry in manifest.preparation_journal:
        identity = (entry.epoch, entry.name)
        if identity in seen:
            raise WorkspaceTransferCorruptError("duplicate preparation journal record")
        seen.add(identity)
        size += len(preparation_journal_bytes(entry))
        entries = len(manifest.entries) + len(seen)
        if entries > limits.max_files or size > limits.max_bytes:
            raise over_budget_error(limits, entries=entries, total_bytes=size)
