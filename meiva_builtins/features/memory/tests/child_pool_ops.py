"""Child process for the `pool_ops` home tests: a from-scratch interpreter importing `pool_ops`.

Usage: `child_pool_ops.py pool_dir`; prints the result.
"""

import sys
from pathlib import Path

from meiva_builtins.features.memory import pool_ops


def resolve_meiva_home() -> Path:
    from base.paths.home import resolve_meiva_home as resolve

    return resolve()


fn = sys.argv[1]
if fn == "pool_dir":
    print(str(pool_ops.pool_dir(resolve_meiva_home())))
else:
    raise ValueError(f"unknown fn {fn!r}")
