# meiva:note
# The mask of a forked child, set between the fork and the exec. `os.umask` is one system call and
# takes no Python-level lock, so it is safe in a child forked from a multi-threaded parent.
# meiva:link base/native_process/umask/masks.py

from __future__ import annotations

import os

from base.native_process.umask.masks import AGENT_CHILD_UMASK


def reset_agent_umask() -> None:
    _ = os.umask(AGENT_CHILD_UMASK)
