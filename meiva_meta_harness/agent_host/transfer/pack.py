"""Write an Agent's files as a bundle, a piece at a time."""

import hashlib
import logging
import stat
import tarfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from os import stat_result
from pathlib import Path

from .manifest import (
    DIGESTS_MEMBER,
    HEADER_MEMBER,
    ITEMS_MEMBER,
    Destination,
    Digests,
    Header,
)
from .tree import CHUNK_BYTES, Tree, walk

_log = logging.getLogger(__name__)


class SourceChangedError(RuntimeError):
    """A file changed while it was packed."""


@dataclass(frozen=True, slots=True)
class PackItem:
    """A directory or file on this Host and its place on the target."""

    source: Path
    destination: Destination


@dataclass(frozen=True, slots=True)
class Size:
    files: int
    bytes: int


def measure(sources: Iterable[Path], *, tree: Tree = walk) -> Size:
    """What packing these will send, to say before it starts. An estimate: the Agent may still
    be running, so what disappears while it is counted is left out."""
    files = total = 0
    for source in sources:
        for _, _, found in tree(source, missing_ok=True):
            if stat.S_ISREG(found.st_mode):
                files += 1
                total += found.st_size
    return Size(files, total)


def _header_block(info: tarfile.TarInfo) -> bytes:
    return info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape")


def _padding(size: int) -> bytes:
    return b"\0" * (-size % tarfile.BLOCKSIZE)


def _document(name: str, body: bytes) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = len(body)
    return _header_block(info) + body + _padding(len(body))


def _member(name: str, path: Path, found: stat_result) -> tarfile.TarInfo | None:
    """The tar header for one entry; None for a socket, pipe or device, which holds no data."""
    info = tarfile.TarInfo(name)
    info.mode = stat.S_IMODE(found.st_mode)
    info.mtime = found.st_mtime
    if stat.S_ISDIR(found.st_mode):
        info.type = tarfile.DIRTYPE
    elif stat.S_ISLNK(found.st_mode):
        info.type = tarfile.SYMTYPE
        info.linkname = str(path.readlink())
    elif stat.S_ISREG(found.st_mode):
        info.size = found.st_size
    else:
        return None
    return info


def _content(path: Path, size: int, hashes: dict[str, str], name: str) -> Iterator[bytes]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        left = size
        while left:
            chunk = handle.read(min(left, CHUNK_BYTES))
            if not chunk:
                raise SourceChangedError(f"{path} shrank while it was packed")
            left -= len(chunk)
            digest.update(chunk)
            yield chunk
        if handle.read(1):
            raise SourceChangedError(f"{path} grew while it was packed")
    yield _padding(size)
    hashes[name] = digest.hexdigest()


def _item(index: int, source: Path, hashes: dict[str, str]) -> Iterator[bytes]:
    for relative, path, found in walk(source):
        name = f"{ITEMS_MEMBER}/{index}/{relative}" if relative else f"{ITEMS_MEMBER}/{index}"
        info = _member(name, path, found)
        if info is None:
            _log.warning("Not transferred, it is not a file, directory or symlink: %s", path)
            continue
        yield _header_block(info)
        if info.isreg():
            yield from _content(path, info.size, hashes, name)


def pack(transfer_id: str, items: Sequence[PackItem]) -> Iterator[bytes]:
    """The bundle's bytes. Nothing is read before the piece that holds it is asked for."""
    header = Header(transfer_id=transfer_id, items=tuple(item.destination for item in items))
    yield _document(HEADER_MEMBER, header.model_dump_json().encode())
    hashes: dict[str, str] = {}
    for index, item in enumerate(items):
        yield from _item(index, item.source, hashes)
    yield _document(DIGESTS_MEMBER, Digests(sha256=hashes).model_dump_json().encode())
    yield b"\0" * (2 * tarfile.BLOCKSIZE)
