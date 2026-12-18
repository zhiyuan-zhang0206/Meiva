from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from base.agents.incarnation.host_sdk import ReadAgentDirectory
from base.api_contracts.agent_roster import AgentDirectoryPage, AgentDirectoryQuery
from services.agent_runner.external_mcp.protocol import McpTool

from .service import HostCapabilityService


@dataclass(frozen=True, slots=True)
class DirectoryBinding:
    name: str
    sdk_request: type[ReadAgentDirectory]
    sdk_grant: str
    query: type[AgentDirectoryQuery]
    page: type[AgentDirectoryPage[int]]
    read: Callable[[HostCapabilityService, AgentDirectoryQuery], Awaitable[AgentDirectoryPage[int]]]

    def mcp(self, service: HostCapabilityService) -> McpTool:
        async def read(
            query: AgentDirectoryQuery, _principal: str | None
        ) -> AgentDirectoryPage[int]:
            return await self.read(service, query)

        return McpTool.bind(
            self.name,
            "List agents by UUID, alias, and label with optional filtering and cursor pagination. "
            "Returns {agents, next_cursor, total}.",
            self.query,
            self.page,
            read,
        )


AGENT_DIRECTORY = DirectoryBinding(
    name="list_agents",
    sdk_request=ReadAgentDirectory,
    sdk_grant="agents.list_agents",
    query=AgentDirectoryQuery,
    page=AgentDirectoryPage[int],
    read=HostCapabilityService.list_agents,
)
