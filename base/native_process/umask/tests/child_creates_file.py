# meiva:note
# Create the file named by argv[1], then, given `--hold`, stay alive until stdin ends. A test runs
# this as the program a spawn site starts, because the file's mode is the mask the site gave its child.

from __future__ import annotations

import sys
from pathlib import Path


def main(argv: list[str]) -> None:
    Path(argv[0]).touch()
    if "--hold" in argv[1:]:
        _ = sys.stdin.read()


if __name__ == "__main__":
    main(sys.argv[1:])
