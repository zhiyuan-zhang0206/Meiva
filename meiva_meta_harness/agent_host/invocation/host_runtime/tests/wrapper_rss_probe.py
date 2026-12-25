"""Fresh-process probe measuring stdio MCP wrapper cold-start RSS and imported modules."""

from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

_FORBIDDEN = ("mcp", "pydantic", "httpx", "anyio", "loguru", "base.host.net.resilience")


def _current_rss_mb() -> float:
    # On Linux, RUSAGE_SELF.ru_maxrss inherits the parent pytest worker's high-water RSS across
    # fork() + execve(); /proc/self/status VmRSS reports the child's actual resident memory.
    proc_status = Path("/proc/self/status")
    if proc_status.exists():
        for line in proc_status.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return rss / divisor


def main() -> None:
    target = sys.argv[1]
    if target == "browser":
        from meiva_meta_harness.desktop.browser import mcp_wrapper

        _ = mcp_wrapper.parse_args
    elif target == "computer":
        from meiva_meta_harness.desktop.computer import mcp_wrapper

        _ = mcp_wrapper.parse_args
    else:
        raise SystemExit(f"unknown target: {target}")
    forbidden = [name for name in _FORBIDDEN if name in sys.modules]
    _ = sys.stdout.write(json.dumps({"rss_mb": _current_rss_mb(), "forbidden": forbidden}) + "\n")


if __name__ == "__main__":
    main()
