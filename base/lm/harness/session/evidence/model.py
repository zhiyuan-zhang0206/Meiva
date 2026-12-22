from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# meiva:link base/lm/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class Indeterminate:
    reason: Literal["unreadable", "over_budget", "unsealed", "ambiguous", "source_changed"]
