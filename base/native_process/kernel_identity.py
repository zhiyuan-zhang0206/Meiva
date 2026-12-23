from __future__ import annotations

from pathlib import Path


def pid_starttime_ticks(pid: int) -> int | None:
    # meiva:note
    # Linux `/proc` start time in clock ticks since boot, or None when unavailable.
    #
    # The command name in field 2 may include spaces or parentheses, so split the
    # stat record only after its final closing parenthesis.
    #
    try:
        line = Path(f"/proc/{pid}/stat").read_text()
        rest = line.rsplit(")", 1)[1].split()
        ticks = int(rest[22 - 3])
        return ticks if ticks > 0 else None
    except (IndexError, OSError, ValueError):
        return None
