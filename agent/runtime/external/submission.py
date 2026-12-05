from collections.abc import Sequence

from agent.runtime.external.harness_foreground import WakePlan
from agent.runtime.external.harness_inbox import mark_input_group, remember_record_inputs
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import SubmissionBatch
from base.lm.harness import HarnessInput
from base.lm.harness.engine import RuntimeSession, TurnEngine


async def authorize_wake_input(
    ctx: MeivaContext, agent_id: int, plan: WakePlan, *, direct: bool
) -> int | None:
    entry = plan.handed[0] if direct else plan.group
    if entry is None:
        return 0
    return await mark_input_group(ctx, agent_id, entry.row_ids, entry.key, direct=direct)


async def submit_harness_inputs(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    inputs: Sequence[HarnessInput],
    *,
    watermark: int | None,
    compaction_note: str,
    recorded: bool,
) -> None:
    if not recorded:
        await remember_record_inputs(ctx, agent_id, [item.key for item in inputs])
    if watermark is not None and isinstance(bridge, RuntimeSession):
        await bridge.submit(
            SubmissionBatch(tuple(inputs), watermark), compaction_note=compaction_note
        )
    else:
        await bridge.deliver(inputs, compaction_note=compaction_note)
