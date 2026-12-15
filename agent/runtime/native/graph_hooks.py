from collections.abc import Awaitable
from typing import Protocol

from langchain_core.runnables import RunnableConfig

from agent.checkpoint import AgentGraph
from agent.runtime.native_contract import NativeCompletion
from base.agents.context import MeivaContext


class CompleteAbort(Protocol):
    def __call__(self, *, planned_stop: bool) -> Awaitable[NativeCompletion]: ...


class NativeGraphHooks(Protocol):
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
    def emit_error(
        self, ctx: MeivaContext, agent_id: int, content: str, *, error_class: str | None = None
    ) -> None: ...
    def flush_node_logs(self, agent_id: int) -> None: ...
    async def link_trace(self, graph: AgentGraph, ctx: MeivaContext, agent_id: int) -> None: ...
