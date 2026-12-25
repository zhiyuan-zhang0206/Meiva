"""Fresh-process probe measuring stdio MCP wrapper cold-start RSS and imported modules."""

from __future__ import annotations

import json
import resource
import sys

_FORBIDDEN = ("mcp", "pydantic", "httpx", "anyio", "loguru", "base.host.net.resilience")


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
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
    _ = sys.stdout.write(json.dumps({"rss_mb": rss / divisor, "forbidden": forbidden}) + "\n")


if __name__ == "__main__":
    main()
