"""Fresh-interpreter probe: does importing one service entry load HTTPX?

Usage: `child_httpx_probe.py <entry>`; prints one JSON line. The entry names match
`ENTRIES` in `test_service_entries_httpx_import.py`.
"""

import json  # pyright: ignore[reportUnusedImport]
import sys


def _import_entry(entry: str) -> None:
    if entry == "memory-indexer":
        import meiva_harness.derived.memory_indexer.daemon  # noqa: F401  # pyright: ignore[reportUnusedImport]
    elif entry == "memory-search":
        import meiva_meta_harness.derived.memory_search.daemon  # pyright: ignore[reportUnusedImport]
    elif entry == "browser-mcp":
        import meiva_meta_harness.desktop.browser.mcp_daemon  # noqa: F401  # pyright: ignore[reportUnusedImport]
    else:
        raise SystemExit(f"unknown entry {entry!r}")


if __name__ == "__main__":
    _import_entry(sys.argv[1])
    sys.stdout.write(json.dumps({"httpx_loaded": "httpx" in sys.modules}) + "\n")
