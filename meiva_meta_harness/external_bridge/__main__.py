from __future__ import annotations

import logging
import os
import sys
import time

from base.paths.home import user_home
from meiva_meta_harness.external_bridge.cli import BridgeCliContext, run_cli


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # httpx logs every request at INFO, and each claimed session polls every few seconds.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ctx = BridgeCliContext(
        environ=dict(os.environ),
        home_dir=user_home(),
        uid=os.geteuid(),
        clock=time.time,
        pid=os.getpid(),
    )
    return run_cli(sys.argv[1:], ctx=ctx)


if __name__ == "__main__":
    raise SystemExit(main())
