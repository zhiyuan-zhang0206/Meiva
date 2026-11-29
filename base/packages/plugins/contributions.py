from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

SurfaceId = Literal[
    "hooks",
    "preparationHooks",
    "sdkNamespaces",
    "sdkWraps",
    "systemPromptSections",
    "compactReminderSections",
    "config",
    "sdkExpansions",
    "state",
    "contextNotes",
    "skillSources",
    "metrics",
    "providers",
    "decisionProviders",
    "schedules",
]


# meiva:link base/packages/plugins/docs/runtime-contributions.md
@dataclass(frozen=True)
class Contribution:
    surface: SurfaceId
    identifier: str
    plugin: str
    detail: str
