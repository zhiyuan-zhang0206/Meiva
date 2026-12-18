from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .cli import BridgeCliContext, run_cli


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    ctx = BridgeCliContext(
        environ=dict(os.environ),
        home_dir=Path.home(),
    )
    return run_cli(sys.argv[1:], ctx=ctx)


if __name__ == "__main__":
    raise SystemExit(main())
