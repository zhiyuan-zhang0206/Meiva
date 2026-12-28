"""Where the target keeps what it has received and not yet placed.

Each item is staged beside its destination, so placing it is one rename on one filesystem. The
record directory keeps the header from the first byte and the manifest once the whole bundle
was verified.
"""

import logging
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from .manifest import Destination, Header, Manifest, Root
from .tree import walk

HEADER_FILE: Final = "header.json"
MANIFEST_FILE: Final = "manifest.json"
_OUTGOING: Final = "out-"
_log = logging.getLogger(__name__)


def outgoing_path(transfers: Path, transfer_id: str) -> Path:
    """Where the source keeps the copies it makes for a bundle while it sends them."""
    return transfers / f"{_OUTGOING}{transfer_id}"


def destination_path(destination: Destination, roots: Mapping[Root, Path]) -> Path:
    return roots[destination.root] / destination.path


def staged_path(target: Path, transfer_id: str, index: int) -> Path:
    return target.parent / f".meiva-transfer-{transfer_id}-{index}"


def read_manifest(record: Path) -> Manifest | None:
    """The manifest of a completely staged bundle, else None."""
    path = record / MANIFEST_FILE
    return Manifest.model_validate_json(path.read_bytes()) if path.is_file() else None


def _remove_tree(tree: Path) -> None:
    # A transferred directory keeps its mode, and a read-only one cannot be emptied.
    for _, path, found in walk(tree):
        if stat.S_ISDIR(found.st_mode):
            path.chmod(stat.S_IMODE(found.st_mode) | stat.S_IRWXU)
    shutil.rmtree(tree)


def discard(record: Path, roots: Mapping[Root, Path]) -> None:
    """Remove what was staged and not placed, and the record. No destination is touched."""
    path = record / HEADER_FILE
    if path.is_file():
        header = Header.model_validate_json(path.read_bytes())
        for index, destination in enumerate(header.items):
            staged = staged_path(destination_path(destination, roots), header.transfer_id, index)
            if staged.is_dir() and not staged.is_symlink():
                _remove_tree(staged)
            else:
                staged.unlink(missing_ok=True)
    if record.exists():
        shutil.rmtree(record)


def discard_interrupted(transfers: Path, roots: Mapping[Root, Path]) -> None:
    """Remove what a killed Host was still sending or receiving. A bundle that was completely
    received stays: its source may have committed the move, and will ask for it."""
    for record in sorted(transfers.iterdir()) if transfers.is_dir() else ():
        try:
            if record.name.startswith(_OUTGOING):
                shutil.rmtree(record)
            elif not (record / MANIFEST_FILE).is_file():
                discard(record, roots)
        except (OSError, ValueError) as error:
            _log.warning("Files of the interrupted transfer %s are left: %s", record, error)
