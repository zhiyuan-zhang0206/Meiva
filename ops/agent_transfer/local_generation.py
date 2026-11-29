# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from base import paths
from base.host.atomic_io import fsync_parent, write_bytes_atomic, write_text_atomic
from ops.agent_transfer.archive_io import extract_verified_workspace, scan_workspace_tree
from ops.agent_transfer.budget import (
    WorkspaceTransferLimits,
    check_bundle_stream_size,
    max_bundle_stream_bytes,
)
from ops.agent_transfer.bundle_plan import decode_bundle, verify_disk_snapshot
from ops.agent_transfer.errors import WorkspaceTransferConflictError, WorkspaceTransferCorruptError
from ops.rpc_schemas.transfer import WorkspaceBundleManifest

_TICKET = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class _Generation:
    transfer_id: str
    state: Literal["pending", "ready"]
    harnesses: tuple[str, ...] = ()


@dataclass(frozen=True)
class LockedWorkspaceGeneration:
    workspace: Path
    marker: Path
    agent_id: int

    def _journal(self) -> _Generation | None:
        try:
            lines = self.marker.read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            return None
        if len(lines) < 2 or not _TICKET.fullmatch(lines[0]):
            raise WorkspaceTransferCorruptError("invalid local workspace generation")
        state = lines[1]
        match state:
            case "pending" | "ready":
                return _Generation(lines[0], state, tuple(lines[2:]))
            case _:
                raise WorkspaceTransferCorruptError("invalid local workspace generation state")

    def _write(self, journal: _Generation) -> None:
        lines = (journal.transfer_id, journal.state, *journal.harnesses)
        write_text_atomic(
            self.marker, "\n".join(lines) + "\n", encoding="ascii", mode=0o600, sync_parent=True
        )

    def generation(self) -> str | None:
        journal = self._journal()
        return journal.transfer_id if journal else None

    def is_ready(self, transfer_id: str, *, harnesses: list[str] | None = None) -> bool:
        journal = self._journal()
        return (
            journal is not None
            and journal.transfer_id == transfer_id
            and journal.state == "ready"
            and (harnesses is None or set(journal.harnesses) == set(harnesses))
        )

    def _ticket(self, transfer_id: str) -> Path:
        if not _TICKET.fullmatch(transfer_id):
            raise WorkspaceTransferCorruptError("invalid workspace transfer ticket")
        return self.workspace.parent / f".transfer-{self.agent_id}-{transfer_id}"

    def _create_ticket(self, ticket: Path) -> None:
        self.workspace.parent.mkdir(parents=True, exist_ok=True)
        fsync_parent(self.workspace.parent)
        ticket.mkdir(mode=0o700, exist_ok=True)
        fsync_parent(ticket)

    def _read_artifact(self, artifact: Path, *, limits: WorkspaceTransferLimits) -> bytes | None:
        try:
            with artifact.open("rb") as stream:
                bundle = stream.read(max_bundle_stream_bytes(limits) + 1)
        except FileNotFoundError:
            return None
        check_bundle_stream_size(len(bundle), limits=limits)
        fsync_parent(artifact)
        return bundle

    def read_export(self, transfer_id: str, *, limits: WorkspaceTransferLimits) -> bytes | None:
        return self._read_artifact(self._ticket(transfer_id) / "export", limits=limits)

    def save_export(self, transfer_id: str, bundle_bytes: bytes) -> None:
        ticket = self._ticket(transfer_id)
        artifact = ticket / "export"
        if artifact.exists():
            raise WorkspaceTransferConflictError("workspace export snapshot is already sealed")
        self._create_ticket(ticket)
        write_bytes_atomic(artifact, bundle_bytes, mode=0o600, sync_parent=True)

    def _decode(
        self,
        transfer_id: str,
        bundle: bytes,
        digest: str,
        limits: WorkspaceTransferLimits,
    ) -> tuple[WorkspaceBundleManifest, bytes]:
        check_bundle_stream_size(len(bundle), limits=limits)
        if hashlib.sha256(bundle).hexdigest() != digest:
            raise WorkspaceTransferCorruptError("workspace transfer staging digest mismatch")
        return decode_bundle(
            bundle, expected_agent_id=self.agent_id, expected_transfer_id=transfer_id, limits=limits
        )

    def _verify_tree(
        self, root: Path, manifest: WorkspaceBundleManifest, limits: WorkspaceTransferLimits
    ) -> None:
        if not root.is_dir() or root.is_symlink():
            raise WorkspaceTransferCorruptError("missing verified workspace")
        verify_disk_snapshot(manifest.entries, scan_workspace_tree(root, limits=limits))

    def staged_manifest(
        self, transfer_id: str, *, digest: str, limits: WorkspaceTransferLimits
    ) -> WorkspaceBundleManifest | None:
        ticket = self._ticket(transfer_id)
        bundle = self._read_artifact(ticket / "bundle", limits=limits)
        if bundle is None:
            return None
        manifest, _ = self._decode(transfer_id, bundle, digest, limits)
        self._verify_tree(ticket / "workspace", manifest, limits)
        return manifest

    def stage(
        self,
        transfer_id: str,
        bundle_bytes: bytes,
        *,
        digest: str,
        limits: WorkspaceTransferLimits,
    ) -> WorkspaceBundleManifest:
        manifest, tar_bytes = self._decode(transfer_id, bundle_bytes, digest, limits)
        old_manifest = self.staged_manifest(transfer_id, digest=digest, limits=limits)
        if old_manifest is not None:
            return old_manifest
        ticket = self._ticket(transfer_id)
        staged = ticket / "workspace"
        self._create_ticket(ticket)
        if staged.exists():
            shutil.rmtree(staged)
        staged.mkdir(mode=0o755)
        extract_verified_workspace(tar_bytes, manifest, staged, limits=limits)
        write_bytes_atomic(ticket / "bundle", bundle_bytes, mode=0o600, sync_parent=True)
        return manifest

    def begin_promotion(self, transfer_id: str, *, expected_generation: str | None) -> None:
        _ = self._ticket(transfer_id)
        generation = self.generation()
        if generation == transfer_id:
            return
        if generation != expected_generation:
            raise WorkspaceTransferConflictError(
                "target workspace generation changed since prepare"
            )
        self._write(_Generation(transfer_id, "pending"))

    def _pending(self, transfer_id: str) -> _Generation:
        journal = self._journal()
        if journal is None or journal.transfer_id != transfer_id or journal.state != "pending":
            raise WorkspaceTransferConflictError(
                "workspace is outside the pending transfer generation"
            )
        return journal

    def promote(
        self, transfer_id: str, *, digest: str, limits: WorkspaceTransferLimits
    ) -> WorkspaceBundleManifest:
        _ = self._pending(transfer_id)
        ticket = self._ticket(transfer_id)
        bundle = self._read_artifact(ticket / "bundle", limits=limits)
        if bundle is None:
            raise WorkspaceTransferCorruptError("missing prepared workspace transfer bundle")
        manifest, _ = self._decode(transfer_id, bundle, digest, limits)
        staged = ticket / "workspace"
        backup = ticket / "previous"
        if staged.exists():
            self._verify_tree(staged, manifest, limits)
            if self.workspace.exists() or self.workspace.is_symlink():
                if backup.exists() or backup.is_symlink():
                    raise WorkspaceTransferConflictError(
                        "target has both an active workspace and a backup"
                    )
                _ = self.workspace.replace(backup)
                fsync_parent(backup)
                fsync_parent(self.workspace)
            _ = staged.replace(self.workspace)
        self._verify_tree(self.workspace, manifest, limits)
        fsync_parent(staged)
        fsync_parent(self.workspace)
        return manifest

    def restored_harnesses(self, transfer_id: str) -> tuple[str, ...]:
        return self._pending(transfer_id).harnesses

    def record_harness(self, transfer_id: str, harness: str) -> None:
        journal = self._pending(transfer_id)
        if harness not in journal.harnesses:
            self._write(replace(journal, harnesses=(*journal.harnesses, harness)))

    def mark_ready(self, transfer_id: str) -> None:
        self._write(replace(self._pending(transfer_id), state="ready"))

    def _remove_ticket(self, transfer_id: str) -> bool:
        ticket = self._ticket(transfer_id)
        if not ticket.exists():
            return False
        shutil.rmtree(ticket)
        fsync_parent(ticket)
        return True

    def abort(self, transfer_id: str) -> bool:
        if self.generation() == transfer_id:
            raise WorkspaceTransferConflictError("cannot abort a promoted workspace generation")
        if (self._ticket(transfer_id) / "previous").exists():
            raise WorkspaceTransferConflictError("cannot abort a ticket with a workspace backup")
        return self._remove_ticket(transfer_id)

    def finish_source(self, transfer_id: str) -> bool:
        return self._remove_ticket(transfer_id)

    def finish_target(self, transfer_id: str) -> bool:
        if not self.is_ready(transfer_id):
            raise WorkspaceTransferConflictError("target workspace is outside the ready generation")
        return self._remove_ticket(transfer_id)


@contextmanager
def lock_workspace_generation(*, home: Path, agent_id: int) -> Generator[LockedWorkspaceGeneration]:
    state = home / "transfer-generations"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fsync_parent(state)
    fd = os.open(state / f"{agent_id}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield LockedWorkspaceGeneration(
            workspace=paths.workspace_path(home, agent_id),
            marker=state / str(agent_id),
            agent_id=agent_id,
        )
    finally:
        os.close(fd)
