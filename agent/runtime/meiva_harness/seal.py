from collections.abc import Sequence
from dataclasses import dataclass, field

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata

from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RowDisposition,
    RuntimeIncarnation,
)

MEIVA_HARNESS_TIMELINE_TURN = "__meiva_harness_timeline_turn"
MEIVA_HARNESS_TIMELINE_TURN_STARTED_AT = "__meiva_harness_timeline_turn_started_at"
MEIVA_HARNESS_SETTLEMENT_MARKER = "__meiva_harness_stall_settlement"
_FINAL_WRITES = "__meiva_harness_final_writes"


@dataclass(frozen=True)
class FinalWrites:
    writes: Sequence[tuple[str, object]]
    task_id: str
    task_path: str


@dataclass
class MeivaHarnessCheckpointWrites:
    by_parent: dict[str, list[FinalWrites]] = field(default_factory=dict)

    def stage(
        self,
        parent: str,
        writes: Sequence[tuple[str, object]],
        task_id: str,
        task_path: str,
    ) -> bool:
        for channel, value in writes:
            if (
                channel == MEIVA_HARNESS_CHECKPOINT_CHANNEL
                and value is not None
                and meiva_harness_checkpoint_needs_settlement(CheckpointSeal.model_validate(value))
            ):
                self.by_parent.setdefault(parent, []).append(
                    FinalWrites(writes, task_id, task_path)
                )
                return True
        return False


def with_final_checkpoint_writes(config: RunnableConfig) -> RunnableConfig:
    return {
        **config,
        "configurable": {
            **config.get("configurable", {}),
            _FINAL_WRITES: MeivaHarnessCheckpointWrites(),
        },
    }


def final_checkpoint_writes(config: RunnableConfig) -> MeivaHarnessCheckpointWrites | None:
    value = config.get("configurable", {}).get(_FINAL_WRITES)
    return value if isinstance(value, MeivaHarnessCheckpointWrites) else None


class _MeivaHarnessMetadata(CheckpointMetadata):
    meiva_harness_checkpoint: dict[str, object]


def meiva_harness_checkpoint_metadata(
    metadata: CheckpointMetadata, evidence: dict[str, object]
) -> CheckpointMetadata:
    sealed: _MeivaHarnessMetadata = {**metadata, "meiva_harness_checkpoint": evidence}
    return sealed


def meiva_harness_checkpoint_needs_settlement(seal: CheckpointSeal) -> bool:
    return (
        seal.final
        or bool(seal.stop_receipts)
        or any(
            row.disposition in (RowDisposition.CONSUME, RowDisposition.DEFER)
            for row in seal.verdicts
        )
    )


def meiva_harness_checkpoint_seal(
    checkpoint: Checkpoint,
    new_versions: ChannelVersions,
    incarnation: RuntimeIncarnation | None,
) -> CheckpointSeal | None:
    if incarnation is None or MEIVA_HARNESS_CHECKPOINT_CHANNEL not in new_versions:
        return None
    value = checkpoint["channel_values"].get(MEIVA_HARNESS_CHECKPOINT_CHANNEL)
    if value is None:
        return None
    seal = CheckpointSeal.model_validate(value)
    _ = incarnation.require_agent(seal.agent_id)
    if any(receipt.request.turn != seal.turn for receipt in seal.stop_receipts):
        raise ValueError("Meiva Harness checkpoint includes a stop receipt for another turn")
    if seal.first_stop is not None and seal.first_stop.turn != seal.turn:
        raise ValueError("Meiva Harness checkpoint first stop targets another turn")
    return seal
