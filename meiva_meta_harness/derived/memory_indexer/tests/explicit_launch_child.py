"""Child process of the explicit-launch test: the service serves from its flags alone."""

from __future__ import annotations

import sys

from meiva_meta_harness.derived.memory_indexer import daemon

if __name__ == "__main__":
    daemon.main(sys.argv[1:])
