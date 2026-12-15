from __future__ import annotations

import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .cli import BridgeCliContext, run_cli


def main() -> int:
    ctx = BridgeCliContext(
        environ=dict(os.environ),
        home_dir=Path.home(),
        python_executable=sys.executable,
        clock=lambda: datetime.now(UTC),
        make_uuid=lambda: uuid.uuid4().hex,
    )
    return run_cli(sys.argv[1:], ctx=ctx)


if __name__ == "__main__":
    raise SystemExit(main())
