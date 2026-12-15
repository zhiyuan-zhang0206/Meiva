import os
import sys
from pathlib import Path


def main() -> None:
    fd = int(sys.argv[1])
    try:
        if os.read(fd, 1) != bytes([1]):
            raise RuntimeError("owner-local child did not receive its launch byte")
    finally:
        os.close(fd)
    Path(sys.argv[2]).touch()


if __name__ == "__main__":
    main()
