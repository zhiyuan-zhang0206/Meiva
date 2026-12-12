# meiva:link cli/docs/fleet-update.md

from __future__ import annotations

import shlex

_BOOTSTRAP = """import sys
from pathlib import Path

root = Path(sys.argv.pop(1)).resolve(strict=True)
sys.path.insert(0, str(root))

def require_target_modules(*names):
    for name in names:
        origin = getattr(sys.modules[name], "__file__", None)
        expected = root / (name.replace(".", "/") + ".py")
        if origin is None or Path(origin).resolve(strict=True) != expected:
            raise SystemExit(f"fleet target source: {name} loaded outside target {root}")

"""


def target_python(root: str, program: str) -> str:
    return f'env -u PYTHONPATH "$py" -I -c {shlex.quote(_BOOTSTRAP + program)} "{root}"'
