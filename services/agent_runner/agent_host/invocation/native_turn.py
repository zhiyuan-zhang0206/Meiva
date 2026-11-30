# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

from functools import partial

from langchain_core.runnables import RunnableConfig

from agent.db.native_stop import read_stop_request
from agent.startup import CHECKPOINT_INTERVAL_KEY
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.native_process.runtime_incarnation import NATIVE_CHECKPOINT_CHANNEL
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.invocation.native_checkpoint import (
    with_final_checkpoint_writes,
)


def bind_native_turn(
    scope: HostedTurnResources,
    ctx: MeivaContext,
    agent_id: int,
    config: RunnableConfig,
    input_update: dict[str, object],
) -> tuple[RunnableConfig, dict[str, object]]:
    incarnation = ctx.original_incarnation
    lease = incarnation.write_lease if incarnation is not None else None
    if ctx.harness is not Harness.MEIVA or incarnation is None or lease is None:
        return config, input_update
    if ctx.ops_pool is None:
        raise RuntimeError("hosted Native turn requires its operations pool")
    incarnation.require_agent(agent_id)
    number = 1 if scope.native_turn is None else scope.native_turn.turn + 1
    scope.native_turn = NativeTurn(
        agent_id, lease.id, number, partial(read_stop_request, ctx.ops_pool, incarnation, number)
    )
    # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
    return (
        native_checkpoint_config(config),
        {**input_update, NATIVE_CHECKPOINT_CHANNEL: None},
    )


def native_checkpoint_config(config: RunnableConfig) -> RunnableConfig:
    forced = {**config.get("configurable", {}), CHECKPOINT_INTERVAL_KEY: 1}
    return with_final_checkpoint_writes({**config, "configurable": forced})
