"""Interpreter paths for the currently imported source checkout, never a moving selector.

The checkout keeps its own venv (`.venv`).
"""

from __future__ import annotations

import sys
from pathlib import Path


def runtime_venv(*, checkout: Path | None = None) -> Path:
    """Return the current checkout's environment or an explicitly targeted checkout."""
    if checkout is not None:
        return checkout / ".venv"
    return Path(sys.prefix)
