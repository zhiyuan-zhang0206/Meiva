"""Stage a bundle on the target Host and verify it, without holding it in memory."""

import hashlib
import os
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from base.host.atomic_io import write_bytes_atomic

from .manifest import (
    DIGESTS_MEMBER,
    HEADER_MEMBER,
    ITEMS_MEMBER,
    Digests,
    Entry,
    Header,
    Manifest,
    Root,
)
from .staging import HEADER_FILE, MANIFEST_FILE, destination_path, staged_path
from .tree import CHUNK_BYTES


class BundleError(ValueError):
    """The stream is not the complete bundle it was announced to be."""


class DestinationExistsError(FileExistsError):
    """Something is already where an item goes."""


def _document(bundle: tarfile.TarFile, member: tarfile.TarInfo | None, name: str) -> bytes:
    body = None if member is None or member.name != name else bundle.extractfile(member)
    if body is None:
        raise BundleError(f"the bundle has no {name} where it belongs")
    return body.read()


def _copy(source: IO[bytes], target: Path) -> str:
    digest = hashlib.sha256()
    with target.open("xb") as handle:
        while chunk := source.read(CHUNK_BYTES):
            digest.update(chunk)
            _ = handle.write(chunk)
    return digest.hexdigest()


@dataclass(slots=True)
class _Staging:
    header: Header
    targets: tuple[Path, ...]
    entries: list[list[Entry]]
    # The directories this bundle made: the only places a later entry may go into.
    directories: dict[str, tuple[Path, tarfile.TarInfo]] = field(
        default_factory=dict[str, tuple[Path, tarfile.TarInfo]]
    )
    hashes: dict[str, str] = field(default_factory=dict[str, str])

    def _place_of(self, name: str) -> tuple[int, str, Path]:
        """The item a member belongs to, its path in the item and where it is staged."""
        match name.split("/"):
            case [root, number, *parts] if root == ITEMS_MEMBER and number.isdecimal():
                index = int(number)
            case _:
                raise BundleError(f"unexpected bundle member: {name}")
        if index >= len(self.targets) or any(part in {"", ".", ".."} for part in parts):
            raise BundleError(f"unexpected bundle member: {name}")
        if not parts:
            return index, "", staged_path(self.targets[index], self.header.transfer_id, index)
        parent = self.directories.get(name.rpartition("/")[0])
        if parent is None:
            raise BundleError(f"bundle member outside its item: {name}")
        return index, "/".join(parts), parent[0] / parts[-1]

    def add(self, bundle: tarfile.TarFile, member: tarfile.TarInfo) -> None:
        index, relative, path = self._place_of(member.name)
        if member.isdir():
            path.mkdir(mode=0o700)
            self.directories[member.name] = (path, member)
            entry = Entry(path=relative, kind="directory")
        elif member.issym() and relative:
            path.symlink_to(member.linkname)
            entry = Entry(path=relative, kind="link", target=member.linkname)
        elif member.isreg() and (content := bundle.extractfile(member)) is not None:
            digest = self.hashes[member.name] = _copy(content, path)
            path.chmod(member.mode)
            os.utime(path, (member.mtime, member.mtime))
            entry = Entry(path=relative, kind="file", size=member.size, sha256=digest)
        else:
            raise BundleError(f"unsupported bundle member: {member.name}")
        self.entries[index].append(entry)

    def finish(self, digests: Digests) -> Manifest:
        if digests.sha256 != self.hashes:
            raise BundleError("the received files differ from the files that were sent")
        if not all(self.entries):
            raise BundleError("the bundle lacks an item its header names")
        # Deepest first, so a read-only directory is closed after what is in it.
        for path, member in reversed(self.directories.values()):
            path.chmod(member.mode)
            os.utime(path, (member.mtime, member.mtime))
        return Manifest(header=self.header, entries=tuple(map(tuple, self.entries)))


def _start(header: Header, roots: Mapping[Root, Path], record: Path) -> _Staging:
    targets = tuple(destination_path(item, roots) for item in header.items)
    for target in targets:
        if os.path.lexists(target):
            raise DestinationExistsError(str(target))
    record.mkdir(mode=0o700, parents=True)
    write_bytes_atomic(record / HEADER_FILE, header.model_dump_json().encode(), sync_parent=True)
    for target in targets:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _Staging(header, targets, [[] for _ in targets])


def _read(
    bundle: tarfile.TarFile, transfer_id: str, roots: Mapping[Root, Path], record: Path
) -> Manifest:
    header = Header.model_validate_json(_document(bundle, bundle.next(), HEADER_MEMBER))
    if header.transfer_id != transfer_id:
        raise BundleError("the bundle belongs to another transfer")
    staging = _start(header, roots, record)
    while (member := bundle.next()) is not None:
        if member.name == DIGESTS_MEMBER:
            body = _document(bundle, member, DIGESTS_MEMBER)
            return staging.finish(Digests.model_validate_json(body))
        staging.add(bundle, member)
        # tarfile keeps every header it has read, and a workspace can hold 100,000s of files.
        bundle.members.clear()  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType]
    raise BundleError("the bundle ended early")


def receive(
    stream: IO[bytes], *, transfer_id: str, roots: Mapping[Root, Path], record: Path
) -> Manifest:
    """Stage the bundle `stream` holds. The manifest is written last, so its presence means every
    file was received and matched its hash. It does not promise they survived a power loss
    (`sync` may return before the disk has them): the source keeps its own copy for that.
    After a failure `staging.discard` removes the rest."""
    try:
        with tarfile.open(fileobj=stream, mode="r|") as bundle:
            manifest = _read(bundle, transfer_id, roots, record)
    except tarfile.TarError as error:
        raise BundleError(f"the bundle cannot be read: {error}") from error
    os.sync()
    write_bytes_atomic(
        record / MANIFEST_FILE, manifest.model_dump_json().encode(), sync_parent=True
    )
    return manifest
