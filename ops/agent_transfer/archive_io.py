# meiva:note
# Deterministic workspace archive packing, safe symlink-aware extraction without `extractall`,
# and post-extraction disk verification.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import shutil
import stat
import tarfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from base import paths
from base.host.atomic_io import fsync_parent, write_bytes_atomic
from ops.agent_transfer.budget import (
    WORKSPACE_TRANSFER_BYTES_SETTING,
    WorkspaceTransferLimits,
    over_budget_during_walk_error,
    over_budget_error,
)
from ops.agent_transfer.bundle_plan import (
    SYMLINK_NORMALIZED_MODE,
    check_workspace_limits,
    encode_bundle,
    validate_relpath,
    verify_disk_snapshot,
)
from ops.agent_transfer.errors import (
    WorkspaceTransferCorruptError,
    WorkspaceTransferTooLargeError,
)
from ops.agent_transfer.preparation_manifest import preparation_journal_bytes
from ops.rpc_schemas.transfer import (
    HarnessTransferPayload,
    HistoricalRecordSnapshot,
    PreparationJournalFile,
    WorkspaceBundleManifest,
    WorkspaceManifestEntry,
)

_READ_CHUNK_BYTES = 1024 * 1024


# meiva:note
# Read one regular file into memory while hashing it, refusing the moment its bytes pass what the
# byte ceiling leaves for it, so a file over the ceiling is never buffered whole.
def _sha256_and_bytes(
    path: Path,
    *,
    relpath: str,
    max_remaining: int,
    limits: WorkspaceTransferLimits,
) -> tuple[str, bytes]:
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        while True:
            chunk = handle.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_remaining:
                raise WorkspaceTransferTooLargeError(
                    f"workspace file {relpath!r} is {total} bytes, past the {max_remaining}-byte "
                    f"remainder of the {limits.max_bytes}-byte transfer ceiling "
                    f"({WORKSPACE_TRANSFER_BYTES_SETTING})"
                )
            digest.update(chunk)
            chunks.append(chunk)
    return digest.hexdigest(), b"".join(chunks)


# meiva:note
# The workspace a transfer may carry: `root` when it is a real directory, None when the agent never
# created one. A symlinked root or a non-directory fails closed.
def _workspace_root(root: Path) -> Path | None:
    if root.is_symlink():
        raise WorkspaceTransferCorruptError("workspace root itself must not be a symlink")
    if not root.exists():
        return None
    if not root.is_dir():
        raise WorkspaceTransferCorruptError("workspace root is not a directory")
    return root


# meiva:note
# Count a workspace's entries (files, directories and symlinks) and its original file bytes from
# `lstat` alone, reading no file content, and refuse it when either axis is over `limits`. This is
# the budget the source checks before it kills the agent's persistent shells or streams a bundle: a
# workspace an order of magnitude over the entry ceiling is refused after one walk instead of after
# hashing and buffering every byte it holds.
def preflight_workspace_budget(root: Path, *, limits: WorkspaceTransferLimits) -> None:
    if _workspace_root(root) is None:
        return
    entries = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        entries += len(dirnames) + len(filenames)
        for name in filenames:
            st = os.lstat(current / name)
            if stat.S_ISREG(st.st_mode):
                total_bytes += st.st_size
    if entries > limits.max_files or total_bytes > limits.max_bytes:
        raise over_budget_error(limits, entries=entries, total_bytes=total_bytes)


# meiva:note
# Walk `root` without following symlinks and return canonical `WorkspaceManifestEntry` items sorted
# by `relpath`. Refuses FIFOs, sockets, and device nodes fail-closed so an unrepresentable entry is
# never silently skipped. The two inline ceilings stop the walk early — entries before any content
# is read, bytes before an oversized file is buffered — and the manifest check at the end reports
# the complete totals.
def scan_workspace_tree(
    root: Path,
    *,
    limits: WorkspaceTransferLimits,
) -> list[WorkspaceManifestEntry]:
    if _workspace_root(root) is None:
        return []

    relpaths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        for name in (*dirnames, *filenames):
            rel = (current / name).relative_to(root).as_posix()
            validate_relpath(rel)
            relpaths.append(rel)
            if len(relpaths) > limits.max_files:
                raise over_budget_during_walk_error(limits, entries=len(relpaths), bytes_read=0)

    relpaths.sort()
    entries: list[WorkspaceManifestEntry] = []
    total_bytes = 0
    for rel in relpaths:
        target = root / PurePosixPath(rel)
        st = os.lstat(target)
        file_mode = st.st_mode
        if stat.S_ISLNK(file_mode):
            link_target = str(target.readlink())
            entries.append(
                WorkspaceManifestEntry(
                    relpath=rel,
                    kind="symlink",
                    mode=SYMLINK_NORMALIZED_MODE,
                    size=0,
                    link_target=link_target,
                )
            )
        elif stat.S_ISDIR(file_mode):
            entries.append(
                WorkspaceManifestEntry(
                    relpath=rel,
                    kind="dir",
                    mode=stat.S_IMODE(file_mode) & 0o777,
                    size=0,
                )
            )
        elif stat.S_ISREG(file_mode):
            digest = hashlib.sha256()
            size = 0
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                while True:
                    chunk = handle.read(_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    size += len(chunk)
                    if total_bytes + size > limits.max_bytes:
                        raise over_budget_during_walk_error(
                            limits,
                            entries=len(relpaths),
                            bytes_read=total_bytes + size,
                        )
                    digest.update(chunk)
            total_bytes += size
            entries.append(
                WorkspaceManifestEntry(
                    relpath=rel,
                    kind="file",
                    mode=stat.S_IMODE(file_mode) & 0o777,
                    size=size,
                    sha256=digest.hexdigest(),
                )
            )
        else:
            raise WorkspaceTransferCorruptError(
                f"unsupported special file in workspace: {rel!r} (mode={oct(file_mode)})"
            )
    check_workspace_limits(entries, limits=limits)
    return entries


_PREPARATION_RECORD = re.compile(r"[0-9a-f]{64}\.json")


def _journal_root(home: Path, agent_id: int) -> Path:
    root = paths.external_preparation_journal_dir(home=home)
    for directory in (root.parent.parent, root.parent, root, root / str(agent_id)):
        _ = _workspace_root(directory)
    return root / str(agent_id)


def _journal_records(root: Path) -> list[tuple[int, Path]]:
    if not root.exists():
        return []
    records: list[tuple[int, Path]] = []
    for directory in sorted(root.iterdir()):
        if not directory.name.isascii() or not directory.name.isdecimal():
            raise WorkspaceTransferCorruptError("invalid preparation journal epoch")
        epoch = int(directory.name)
        if str(epoch) != directory.name:
            raise WorkspaceTransferCorruptError("noncanonical preparation journal epoch")
        _ = _workspace_root(directory)
        for path in sorted(directory.iterdir()):
            if _PREPARATION_RECORD.fullmatch(path.name):
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise WorkspaceTransferCorruptError("preparation journal record is not a file")
                records.append((epoch, path))
    return records


def _collect_preparation_journal(
    home: Path,
    agent_id: int,
    *,
    entries: int,
    total_bytes: int,
    limits: WorkspaceTransferLimits,
) -> list[PreparationJournalFile]:
    records: list[PreparationJournalFile] = []
    for epoch, path in _journal_records(_journal_root(home, agent_id)):
        entries += 1
        if entries > limits.max_files:
            raise over_budget_during_walk_error(limits, entries=entries, bytes_read=total_bytes)
        digest, data = _sha256_and_bytes(
            path,
            relpath=f"{epoch}/{path.name}",
            max_remaining=limits.max_bytes - total_bytes,
            limits=limits,
        )
        total_bytes += len(data)
        records.append(
            PreparationJournalFile(
                epoch=epoch,
                name=path.name,
                sha256=digest,
                content_b64=base64.b64encode(data).decode("ascii"),
            )
        )
    return records


def import_preparation_journal(home: Path, manifest: WorkspaceBundleManifest) -> None:
    root = _journal_root(home, manifest.agent_id)
    existing = {(epoch, path.name): path for epoch, path in _journal_records(root)}
    for entry in manifest.preparation_journal:
        data = preparation_journal_bytes(entry)
        path = root / str(entry.epoch) / entry.name
        _ = existing.pop((entry.epoch, entry.name), None)
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        write_bytes_atomic(path, data, mode=0o600, sync_parent=True)
        fsync_parent(path.parent)
    for path in existing.values():
        path.unlink(missing_ok=True)
        fsync_parent(path)
    expected = {(entry.epoch, entry.name): entry.sha256 for entry in manifest.preparation_journal}
    for epoch, path in _journal_records(root):
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if expected.pop((epoch, path.name), None) != digest:
            raise WorkspaceTransferCorruptError("promoted preparation journal digest changed")
    if expected:
        raise WorkspaceTransferCorruptError("promoted preparation journal record is missing")
    if root.exists():
        fsync_parent(root)


def _empty_workspace_bundle(
    *,
    home: Path,
    agent_id: int,
    transfer_id: str,
    source_machine: str,
    killed_shell_sessions: list[int],
    limits: WorkspaceTransferLimits,
    harness_transfers: Sequence[HarnessTransferPayload] = (),
    harnesses_not_transferred: Sequence[str] = (),
    historical_records: Sequence[HistoricalRecordSnapshot] = (),
) -> tuple[WorkspaceBundleManifest, bytes]:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz", format=tarfile.PAX_FORMAT):
        pass
    tar_bytes = tar_buf.getvalue()
    manifest = WorkspaceBundleManifest(
        agent_id=agent_id,
        transfer_id=transfer_id,
        source_machine=source_machine,
        entries=[],
        files_count=0,
        total_file_bytes=0,
        tar_bytes=len(tar_bytes),
        tar_sha256=hashlib.sha256(tar_bytes).hexdigest(),
        killed_shell_sessions=killed_shell_sessions,
        harness_transfers=list(harness_transfers),
        harnesses_not_transferred=list(harnesses_not_transferred),
        historical_records=list(historical_records),
        preparation_journal=_collect_preparation_journal(
            home, agent_id, entries=0, total_bytes=0, limits=limits
        ),
    )
    return manifest, encode_bundle(manifest, tar_bytes, limits=limits)


def _pack_single_entry(
    archive: tarfile.TarFile,
    ws_dir: Path,
    rel: str,
    *,
    max_remaining: int,
    limits: WorkspaceTransferLimits,
) -> tuple[WorkspaceManifestEntry, int]:
    target = ws_dir / PurePosixPath(rel)
    st = os.lstat(target)
    file_mode = st.st_mode
    info = tarfile.TarInfo(name=rel)
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = int(st.st_mtime)
    if stat.S_ISLNK(file_mode):
        link_target = str(target.readlink())
        info.type = tarfile.SYMTYPE
        info.mode = SYMLINK_NORMALIZED_MODE
        info.size = 0
        info.linkname = link_target
        archive.addfile(info)
        return (
            WorkspaceManifestEntry(
                relpath=rel,
                kind="symlink",
                mode=SYMLINK_NORMALIZED_MODE,
                size=0,
                link_target=link_target,
            ),
            0,
        )
    if stat.S_ISDIR(file_mode):
        perm = stat.S_IMODE(file_mode) & 0o777
        info.type = tarfile.DIRTYPE
        info.mode = perm
        info.size = 0
        archive.addfile(info)
        return WorkspaceManifestEntry(relpath=rel, kind="dir", mode=perm, size=0), 0
    if stat.S_ISREG(file_mode):
        perm = stat.S_IMODE(file_mode) & 0o777
        sha256, content = _sha256_and_bytes(
            target, relpath=rel, max_remaining=max_remaining, limits=limits
        )
        info.type = tarfile.REGTYPE
        info.mode = perm
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
        return (
            WorkspaceManifestEntry(
                relpath=rel,
                kind="file",
                mode=perm,
                size=len(content),
                sha256=sha256,
            ),
            len(content),
        )
    raise WorkspaceTransferCorruptError(
        f"unsupported special file in workspace: {rel!r} (mode={oct(file_mode)})"
    )


# meiva:note
# Pack `<home>/workspaces/<agent_id>` into a deterministic `MEIVA_WS_V1` bundle stream.
#
# An agent that never created its workspace directory exports cleanly as an empty 0-entry manifest
# and materializes an empty workspace directory on the target machine. If a file changes on disk
# while packing, the re-scan check rejects the export fail-closed.
def pack_workspace(
    *,
    home: Path,
    agent_id: int,
    transfer_id: str,
    source_machine: str,
    killed_shell_sessions: list[int],
    limits: WorkspaceTransferLimits,
    harness_transfers: Sequence[HarnessTransferPayload] = (),
    harnesses_not_transferred: Sequence[str] = (),
    historical_records: Sequence[HistoricalRecordSnapshot] = (),
) -> tuple[WorkspaceBundleManifest, bytes]:
    ws_dir = paths.workspace_path(home, agent_id)
    if _workspace_root(ws_dir) is None:
        return _empty_workspace_bundle(
            home=home,
            agent_id=agent_id,
            transfer_id=transfer_id,
            source_machine=source_machine,
            killed_shell_sessions=killed_shell_sessions,
            limits=limits,
            harness_transfers=harness_transfers,
            harnesses_not_transferred=harnesses_not_transferred,
            historical_records=historical_records,
        )

    relpaths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ws_dir, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        for name in (*dirnames, *filenames):
            rel = (current / name).relative_to(ws_dir).as_posix()
            validate_relpath(rel)
            relpaths.append(rel)
            if len(relpaths) > limits.max_files:
                raise over_budget_during_walk_error(limits, entries=len(relpaths), bytes_read=0)
    relpaths.sort()

    entries: list[WorkspaceManifestEntry] = []
    total_bytes = 0
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        for rel in relpaths:
            entry, added_bytes = _pack_single_entry(
                archive,
                ws_dir,
                rel,
                max_remaining=limits.max_bytes - total_bytes,
                limits=limits,
            )
            total_bytes += added_bytes
            entries.append(entry)

    after_entries = scan_workspace_tree(ws_dir, limits=limits)
    verify_disk_snapshot(entries, after_entries)

    files_count, checked_bytes = check_workspace_limits(entries, limits=limits)
    tar_bytes = tar_buf.getvalue()
    manifest = WorkspaceBundleManifest(
        agent_id=agent_id,
        transfer_id=transfer_id,
        source_machine=source_machine,
        entries=entries,
        files_count=files_count,
        total_file_bytes=checked_bytes,
        tar_bytes=len(tar_bytes),
        tar_sha256=hashlib.sha256(tar_bytes).hexdigest(),
        killed_shell_sessions=killed_shell_sessions,
        harness_transfers=list(harness_transfers),
        harnesses_not_transferred=list(harnesses_not_transferred),
        historical_records=list(historical_records),
        preparation_journal=_collect_preparation_journal(
            home, agent_id, entries=len(entries), total_bytes=checked_bytes, limits=limits
        ),
    )
    return manifest, encode_bundle(manifest, tar_bytes, limits=limits)


def _ensure_no_symlink_ancestors(stage_dir: Path, relpath: str) -> Path:
    parts = PurePosixPath(relpath).parts
    cursor = stage_dir
    for part in parts[:-1]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise WorkspaceTransferCorruptError(
                f"archive entry {relpath!r} traverses symlink ancestor {cursor.name!r}"
            )
        if not cursor.exists():
            cursor.mkdir(mode=0o755)
        elif not cursor.is_dir():
            raise WorkspaceTransferCorruptError(
                f"archive entry {relpath!r} has non-directory ancestor {cursor.name!r}"
            )
    dest = cursor / parts[-1]
    if dest.exists() or dest.is_symlink():
        raise WorkspaceTransferCorruptError(f"duplicate extracted path: {relpath!r}")
    return dest


def _extract_regular_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    expected: WorkspaceManifestEntry,
    dest: Path,
) -> None:
    if expected.kind != "file":
        raise WorkspaceTransferCorruptError(
            f"tar member {expected.relpath!r} is a regular file, expected {expected.kind}"
        )
    extracted = archive.extractfile(member)
    if extracted is None:
        raise WorkspaceTransferCorruptError(f"tar file {expected.relpath!r} has no byte stream")
    digest = hashlib.sha256()
    written = 0
    with dest.open("wb") as out:
        while True:
            chunk = extracted.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > expected.size:
                raise WorkspaceTransferCorruptError(
                    f"tar file {expected.relpath!r} exceeds manifest size {expected.size}"
                )
            digest.update(chunk)
            _ = out.write(chunk)
        if written != expected.size or digest.hexdigest() != expected.sha256:
            raise WorkspaceTransferCorruptError(
                f"tar file {expected.relpath!r} failed size or sha256 verification"
            )
        out.flush()
        os.fchmod(out.fileno(), expected.mode & 0o777)
        os.fsync(out.fileno())


def _extract_one_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    expected: WorkspaceManifestEntry,
    stage_dir: Path,
    pending_dir_modes: list[tuple[Path, int]],
) -> None:
    dest = _ensure_no_symlink_ancestors(stage_dir, expected.relpath)
    if member.isdir():
        if expected.kind != "dir":
            raise WorkspaceTransferCorruptError(
                f"tar member {expected.relpath!r} is a directory, expected {expected.kind}"
            )
        dest.mkdir(mode=0o700)
        pending_dir_modes.append((dest, expected.mode & 0o777))
        return
    if member.issym():
        if expected.kind != "symlink" or member.linkname != expected.link_target:
            raise WorkspaceTransferCorruptError(
                f"tar symlink {expected.relpath!r} does not match manifest"
            )
        dest.symlink_to(member.linkname)
        return
    if member.isreg():
        _extract_regular_member(archive, member, expected, dest)
        return
    raise WorkspaceTransferCorruptError(f"unsupported tar member kind for {expected.relpath!r}")


def extract_verified_workspace(
    tar_bytes: bytes,
    manifest: WorkspaceBundleManifest,
    stage_dir: Path,
    *,
    limits: WorkspaceTransferLimits,
) -> None:
    expected_by_path = {entry.relpath: entry for entry in manifest.entries}
    pending_dir_modes: list[tuple[Path, int]] = []
    seen_members: set[str] = set()

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as archive:
        for member in archive:
            rel = validate_relpath(member.name)
            if rel in seen_members:
                raise WorkspaceTransferCorruptError(f"duplicate tar member: {rel!r}")
            seen_members.add(rel)
            expected = expected_by_path.get(rel)
            if expected is None:
                raise WorkspaceTransferCorruptError(
                    f"tar archive contains unexpected member {rel!r}"
                )
            _extract_one_member(archive, member, expected, stage_dir, pending_dir_modes)

    for dir_path, mode in reversed(pending_dir_modes):
        fd = os.open(dir_path, os.O_RDONLY)
        try:
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
    verify_disk_snapshot(manifest.entries, scan_workspace_tree(stage_dir, limits=limits))
    fsync_parent(stage_dir / "entry")


# meiva:note
# Verify `<home>/workspaces` is writable on the target host before the source exports anything.
def prepare_target_workspace(*, home: Path, agent_id: int, transfer_id: str) -> tuple[Path, bool]:
    workspaces = paths.workspaces_root(home=home)
    workspaces.mkdir(parents=True, exist_ok=True)
    probe = workspaces / f".prepare-{agent_id}-{transfer_id}"
    probe.write_bytes(b"ok")
    probe.unlink()
    ws_dir = paths.workspace_path(home, agent_id)
    return ws_dir, (ws_dir.exists() or ws_dir.is_symlink())


def _remove_path(path: Path) -> bool:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return True
    if path.exists():
        shutil.rmtree(path)
        return True
    return False


def retire_source_workspace(*, home: Path, agent_id: int, transfer_id: str) -> bool:
    workspace = paths.workspace_path(home, agent_id)
    retired = workspace.with_name(f".retired-{agent_id}-{transfer_id}")
    cleaned = _remove_path(retired)
    if workspace.exists() or workspace.is_symlink():
        _ = workspace.replace(retired)
        fsync_parent(retired)
        cleaned = _remove_path(retired)
    if cleaned:
        fsync_parent(retired)
    return cleaned
