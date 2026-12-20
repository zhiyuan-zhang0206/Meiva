import os

import psutil

__all__ = ["has_live_group_members"]


def has_live_group_members(pgid: int) -> bool:
    """Observe live members of a process group created by a test."""
    for process in psutil.process_iter():
        try:
            if os.getpgid(process.pid) == pgid and process.status() != psutil.STATUS_ZOMBIE:
                return True
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
    return False
