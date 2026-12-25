"""Fresh-process import probe verifying stdio MCP wrappers stay free of heavy deps."""

from __future__ import annotations

import json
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
    loaded = [name for name in _FORBIDDEN if name in sys.modules]
    _ = sys.stdout.write(json.dumps(loaded) + "\n")


if __name__ == "__main__":
    main()
