from collections.abc import Awaitable
from typing import Protocol
from uuid import UUID

from langchain_core.runnables import RunnableConfig

from meiva_harness.agent.checkpoint import AgentGraph
from meiva_harness.agent.runtime.meiva_harness_contract import MeivaHarnessCompletion
from meiva_harness.context.turn.run import HarnessContext


class CompleteAbort(Protocol):
    def __call__(self, *, planned_stop: bool) -> Awaitable[MeivaHarnessCompletion]: ...


class MeivaHarnessGraphHooks(Protocol):
    def configure(self, thread_id: str, ctx: HarnessContext) -> RunnableConfig: ...
    def prepare_abort(
        self,
        error: Exception,
        graph: AgentGraph,
        saver: object,
        agent_id: UUID,
        ctx: HarnessContext,
        config: RunnableConfig,
        /,
    ) -> CompleteAbort | None: ...
    def is_settled_abort(self, error: BaseException, /) -> bool: ...
    def flush_node_logs(self, agent_id: UUID) -> None: ...
