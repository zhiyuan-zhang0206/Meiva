"""Measure the indexer daemon's cold import in a fresh interpreter."""

import sys
import time

if __name__ == "__main__":
    started = time.monotonic()
    import meiva_meta_harness.derived.memory_indexer.daemon  # noqa: F401  # pyright: ignore[reportUnusedImport]

    sys.stdout.write(str(time.monotonic() - started))
