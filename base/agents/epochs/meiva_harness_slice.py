# meiva:link base/agents/epochs/docs/meiva-harness-slice.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from base.agents.epochs.model import HarnessEpoch
from base.agents.history.timeline_item import TimelineItem

MEIVA_HARNESS = "meiva"


@dataclass(frozen=True, slots=True)
class MeivaHarnessEpochSlice:
    not_before: datetime | None
    before: datetime | None
    first: bool

    def holds(self, moment: datetime | None) -> bool:
        if moment is None:
            return self.first
        return (self.not_before is None or moment >= self.not_before) and (
            self.before is None or moment < self.before
        )


def meiva_harness_slice_of(
    epochs: Sequence[HarnessEpoch], seq: int
) -> MeivaHarnessEpochSlice | None:
    meiva_harness_epochs = [epoch for epoch in epochs if epoch.harness == MEIVA_HARNESS]
    if len(meiva_harness_epochs) < 2:
        return None
    epoch = next(epoch for epoch in meiva_harness_epochs if epoch.seq == seq)
    return MeivaHarnessEpochSlice(
        not_before=None if epoch is meiva_harness_epochs[0] else epoch.started_at,
        before=epoch.ended_at,
        first=epoch is meiva_harness_epochs[0],
    )


def apply_meiva_harness_slice(
    items: Sequence[TimelineItem], epoch_slice: MeivaHarnessEpochSlice | None
) -> list[TimelineItem]:
    if epoch_slice is None:
        return list(items)
    stamps = effective_meiva_harness_stamps([item.created_at for item in items])
    return [item for item, stamp in zip(items, stamps, strict=True) if epoch_slice.holds(stamp)]


def effective_meiva_harness_stamps(values: Sequence[str | None]) -> list[datetime | None]:
    stamps: list[datetime | None] = []
    previous: datetime | None = None
    for value in values:
        previous = moment_of(value) or previous
        stamps.append(previous)
    return stamps


def moment_of(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
