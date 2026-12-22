"""Says ``ready`` once its code runs, then waits on stdin; never imported by a production entry.

Run as ``python _argv_child.py <any arguments>``.
"""

from __future__ import annotations

import sys

if __name__ == "__main__":
    _ = sys.stdout.write("ready\n")
    sys.stdout.flush()
    _ = sys.stdin.read()
