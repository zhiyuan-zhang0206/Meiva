"""Owner-only files on a deploy target: everything the deployer stages, backs up or installs.

A rendered launchd plist keeps the installed one's `EnvironmentVariables`, so it can carry a
credential (a host plist may hold a retired Claude subscription token); the staged host config and
the cluster token are secrets of their own. So every file the deployer writes on a target through its
shell, and every plist its scripts copy into place, into a backup or back from one, is born mode
0600: `private_copy` writes a fresh `mktemp` file (created 0600) beside the destination and renames
it over the target. A destination that was 0644 is replaced, never rewritten in place, and no file
is narrowed by a chmod after its bytes landed. The scripts run under `umask 077`, so each directory
they create is 0700.
"""

from __future__ import annotations

import shlex
from typing import Final, Protocol


class Shell(Protocol):
    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]: ...


# The prelude of every deployer script that writes on a target. `private_copy SRC DST` copies SRC
# (`-` is stdin) to DST as a new mode-0600 file renamed into place; on a failure DST stays as it
# was and the temporary file is removed.
OWNER_ONLY_SH: Final[str] = """\
umask 077
private_copy() { t=$(mktemp "$(dirname "$2")/.$(basename "$2").XXXXXX") || return 1
  cat "$1" > "$t" && mv -f "$t" "$2" && return 0; rm -f "$t"; return 1; }
"""


def write_private(shell: Shell, path: str, data: bytes) -> None:
    """Atomically write `data` (sent on stdin, never on the command line) as a mode-0600 file."""
    q = shlex.quote(path)
    rc, _ = shell.sh(f'{OWNER_ONLY_SH}mkdir -p "$(dirname {q})" && private_copy - {q}', data)
    if rc != 0:
        raise RuntimeError(f"private write failed: {path}")
