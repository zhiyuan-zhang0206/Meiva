# meiva:note
# The process that owns a slow foreground command and is killed while waiting for it. It prints the
# command's process group first.
from __future__ import annotations

import os
import sys
from pathlib import Path

from base.paths.tests.fake_scratch import FakeScratch
from meiva.shell.foreground import ForegroundCommand


def main(root: Path) -> None:
    command = ForegroundCommand.start(
        "sleep 300", cwd=str(root), env={"PATH": os.defpath}, scratch=FakeScratch(root)
    )
    _ = sys.stdout.write(f"{command.pid}\n")
    _ = sys.stdout.flush()
    _ = command.wait(300)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
