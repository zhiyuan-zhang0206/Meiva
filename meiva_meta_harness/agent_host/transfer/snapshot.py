"""Copy a directory of Agent databases into one that can be packed."""

import logging
import shutil
import stat
from pathlib import Path

from base.db.sqlite.schema import copy_database

from .tree import walk

_log = logging.getLogger(__name__)
_DATABASE = ".db"
_SIDE_FILES = (".db-wal", ".db-shm")


def snapshot(source: Path, target: Path) -> None:
    """Copy `source` to the new directory `target`: each SQLite database through its backup API,
    which includes what is still in its WAL, and every other file as it is. A socket, pipe or
    device holds no data and is left out."""
    # Readers of a database come and go, and their side files with them.
    for relative, path, found in walk(source, skip=_SIDE_FILES):
        copy = target / relative
        if stat.S_ISDIR(found.st_mode):
            copy.mkdir(mode=0o700)
        elif path.name.endswith(_DATABASE) and stat.S_ISREG(found.st_mode):
            copy_database(path, copy)
            copy.chmod(stat.S_IMODE(found.st_mode))
        elif not (stat.S_ISREG(found.st_mode) or stat.S_ISLNK(found.st_mode)):
            _log.warning("Not copied, it is not a file, directory or symlink: %s", path)
        else:
            _ = shutil.copy2(path, copy, follow_symlinks=False)
