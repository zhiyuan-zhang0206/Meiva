"""Module entrypoint for `python -m meiva_meta_harness.host_root`."""

from __future__ import annotations

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
