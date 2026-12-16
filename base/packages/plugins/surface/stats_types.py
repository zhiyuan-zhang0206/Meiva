# meiva:note
# Pure value types for plugin status-panel cards: a card's declared identity and a labelled reset.

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

_STAT_CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class StatReset(BaseModel):
    # meiva:note
    # A labelled quota deadline; reaching it does not confirm refreshed quota.
    model_config = ConfigDict(frozen=True, extra="forbid")
    label: str = Field(min_length=1, max_length=64)
    resets_at: AwareDatetime


@dataclass(frozen=True)
class StatCardSpec:
    id: str
    label: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.id, str)
            or not (1 <= len(self.id) <= 64)
            or not _STAT_CARD_ID_RE.match(self.id)
        ):
            raise ValueError(
                f"StatCardSpec.id must match ^[a-z0-9][a-z0-9_-]*$ and have length 1..64, got {self.id!r}"
            )
        if (
            not isinstance(self.label, str)
            or not (1 <= len(self.label) <= 80)
            or self.label != self.label.strip()
        ):
            raise ValueError(
                f"StatCardSpec.label must be a non-empty stripped string of length 1..80, got {self.label!r}"
            )
