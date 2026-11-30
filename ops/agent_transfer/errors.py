# meiva:note
# Workspace transfer failures include conflicts, limits, corruption and a staged import that
# needs its sealed bundle before it can continue. The caller maps the typed `reason` to an
# HTTP status or a recovery step.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations


class WorkspaceTransferError(ValueError):
    reason: str = "transfer_error"


class WorkspaceTransferConflictError(WorkspaceTransferError):
    reason: str = "transfer_conflict"


class WorkspaceTransferBundleRequiredError(WorkspaceTransferError):
    reason: str = "transfer_bundle_required"


class WorkspaceTransferTooLargeError(WorkspaceTransferError):
    reason: str = "transfer_too_large"


class WorkspaceTransferCorruptError(WorkspaceTransferError):
    reason: str = "transfer_corrupt"
