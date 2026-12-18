# meiva:note
# Write the process's own mask, in octal, and whether the environment variable named by argv[2]
# reached it, to the file named by argv[1].

from __future__ import annotations

import os
import sys
from pathlib import Path


def main(report: Path, variable: str) -> None:
    mask = os.umask(0)
    _ = report.write_text(f"{mask:o} {variable in os.environ}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
