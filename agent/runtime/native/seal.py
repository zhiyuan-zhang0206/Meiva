# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

from collections.abc import Sequence
from dataclasses import dataclass, field

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata

from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RowDisposition,
    RuntimeIncarnation,
    StopTarget,
)

NATIVE_TIMELINE_TURN = "__meiva_native_timeline_turn"
NATIVE_TIMELINE_TURN_STARTED_AT = "__meiva_native_timeline_turn_started_at"
_FINAL_WRITES = "__meiva_native_final_writes"


@dataclass(frozen=True)
class FinalWrites:
    writes: Sequence[tuple[str, object]]
    task_id: str
    task_path: str


@dataclass
class NativeCheckpointWrites:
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
                channel == NATIVE_CHECKPOINT_CHANNEL
                and value is not None
                and native_checkpoint_needs_settlement(CheckpointSeal.model_validate(value))
            ):
                self.by_parent.setdefault(parent, []).append(
                    FinalWrites(writes, task_id, task_path)
                )
                return True
        return False


def with_final_checkpoint_writes(config: RunnableConfig) -> RunnableConfig:
    return {
        **config,
        "configurable": {**config.get("configurable", {}), _FINAL_WRITES: NativeCheckpointWrites()},
    }


def final_checkpoint_writes(config: RunnableConfig) -> NativeCheckpointWrites | None:
    value = config.get("configurable", {}).get(_FINAL_WRITES)
    return value if isinstance(value, NativeCheckpointWrites) else None


class _NativeMetadata(CheckpointMetadata):
    native_checkpoint: dict[str, object]


def native_checkpoint_metadata(
    metadata: CheckpointMetadata, evidence: dict[str, object]
) -> CheckpointMetadata:
    sealed: _NativeMetadata = {**metadata, "native_checkpoint": evidence}
    return sealed


def native_checkpoint_needs_settlement(seal: CheckpointSeal) -> bool:
    return (
        seal.final
        or bool(seal.stop_receipts)
        or any(
            row.disposition in (RowDisposition.CONSUME, RowDisposition.DEFER)
            for row in seal.verdicts
        )
    )


def native_checkpoint_seal(
    checkpoint: Checkpoint,
    new_versions: ChannelVersions,
    incarnation: RuntimeIncarnation | None,
) -> CheckpointSeal | None:
    lease = incarnation.write_lease if incarnation is not None else None
    if lease is None or lease.harness != "meiva" or NATIVE_CHECKPOINT_CHANNEL not in new_versions:
        return None
    value = checkpoint["channel_values"].get(NATIVE_CHECKPOINT_CHANNEL)
    if value is None:
        return None
    seal = CheckpointSeal.model_validate(value)
    if incarnation is None or (seal.agent_id, seal.lease_id) != (incarnation.agent_id, lease.id):
        raise ValueError("Native checkpoint targets a different admitted writer")
    target = StopTarget(incarnation.generation, lease.id, seal.turn)
    if any(not target.matches_turn(receipt.request.target) for receipt in seal.stop_receipts):
        raise ValueError("Native checkpoint includes a stop receipt for another turn")
    if seal.first_stop is not None and not target.matches_turn(seal.first_stop.target):
        raise ValueError("Native checkpoint first stop targets another turn")
    return seal
