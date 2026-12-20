from collections.abc import Awaitable
from typing import Protocol

from langchain_core.runnables import RunnableConfig

from meiva.support.context import MeivaContext
from meiva_harness.agent.checkpoint import AgentGraph
from meiva_harness.agent.runtime.meiva_harness_contract import MeivaHarnessCompletion


class CompleteAbort(Protocol):
    def __call__(self, *, planned_stop: bool) -> Awaitable[MeivaHarnessCompletion]: ...


class MeivaHarnessGraphHooks(Protocol):
    def configure(self, agent_id: int, ctx: MeivaContext) -> RunnableConfig: ...
    def prepare_abort(
        self,
        error: Exception,
        graph: AgentGraph,
        saver: object,
        agent_id: int,
        ctx: MeivaContext,
        config: RunnableConfig,
        /,
    ) -> CompleteAbort | None: ...
    def is_settled_abort(self, error: BaseException, /) -> bool: ...
    def flush_node_logs(self, agent_id: int) -> None: ...
