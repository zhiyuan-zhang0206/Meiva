from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from base.paths.home import user_home
from meiva_meta_harness.external_bridge.cli import BridgeCliContext, run_cli


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    ctx = BridgeCliContext(
        environ=dict(os.environ),
        home_dir=user_home(),
        # The LaunchAgent outlives the release virtualenv used to install it.
        python_executable=Path(sys.executable),
    )
    return run_cli(sys.argv[1:], ctx=ctx)


if __name__ == "__main__":
    raise SystemExit(main())
