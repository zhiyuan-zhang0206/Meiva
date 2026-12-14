from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from base.lm.harness import BridgeEvent, ToolResult, ToolUse, TurnStarted
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    MAX_OWNER_WORK_STEPS,
    OwnerWorkName,
    OwnerWorkStep,
)

_PUBLIC_NAMES: dict[str, OwnerWorkName] = {
    "read": "Read file",
    "read_file": "Read file",
    "view_file": "Read file",
    "list_dir": "List files",
    "list_files": "List files",
    "ls": "List files",
    "webfetch": "Read webpage",
    "web_fetch": "Read webpage",
    "read_url_content": "Read webpage",
    "glob": "Search",
    "grep": "Search",
    "find_by_name": "Search",
    "grep_search": "Search",
    "toolsearch": "Search",
    "tool_search": "Search",
    "bash": "Run command",
    "command": "Run command",
    "run_command": "Run command",
    "exec_command": "Run command",
    "execute_code": "Run command",
    "shell": "Run command",
    "shell_command": "Run command",
    "edit": "Edit file",
    "multiedit": "Edit file",
    "patch": "Edit file",
    "apply_patch": "Edit file",
    "replace_file_content": "Edit file",
    "multi_replace_file_content": "Edit file",
    "write": "Write file",
    "write_file": "Write file",
    "write_to_file": "Write file",
    "websearch": "Web search",
    "web_search": "Web search",
    "search_web": "Web search",
    "agent": "Delegate",
    "task": "Delegate",
    "spawnagent": "Delegate",
    "spawn_agent": "Delegate",
    "mcp__meiva_owner__spawn_agent": "Delegate",
    "mcp:meiva_owner/spawn_agent": "Delegate",
    "mcp_meiva_owner_spawn_agent": "Delegate",
}


def safe_work_name(name: str) -> OwnerWorkName:
    if len(name) > 256:
        return "Tool"
    normalized = name.casefold()
    if public := _PUBLIC_NAMES.get(normalized):
        return public
    if normalized.startswith(("mcp__", "mcp:", "mcp_meiva_")):
        return "Use MCP tool"
    return "Tool"


def _proves_current_tool(event: ToolUse | ToolResult, input_key: str | None) -> bool:
    return (
        isinstance(event, ToolUse)
        and input_key is not None
        and event.record_input_key == input_key
        and bool(event.block)
    )


@dataclass(slots=True)
class ProviderWorkSteps:
    publish: Callable[[OwnerWorkStep], Awaitable[None]]
    _steps: dict[str, OwnerWorkStep] = field(default_factory=dict[str, OwnerWorkStep], init=False)
    _recorded_tools: set[str] = field(default_factory=set[str], init=False)
    _confirmed: bool = field(default=False, init=False)
    _superseded: bool = field(default=False, init=False)

    async def observe(
        self,
        event: BridgeEvent,
        origin: tuple[str, int],
        *,
        admitted: bool,
        current: bool = True,
        input_key: str | None = None,
    ) -> None:
        if not self._matches_origin(event, origin, current=current, admitted=admitted):
            self._superseded = True
            self._steps.clear()
            self._recorded_tools.clear()
            return
        if admitted and not self._confirmed:
            self._confirmed = True
            for tool_id, step in self._steps.items():
                if tool_id not in self._recorded_tools:
                    await self.publish(step)
        if isinstance(event, (ToolUse, ToolResult)) and event.turn_id == origin[0]:
            step = self._project(event)
            if step is None:
                return
            if _proves_current_tool(event, input_key):
                self._recorded_tools.add(event.tool_use_id)
            if admitted or event.tool_use_id in self._recorded_tools:
                await self.publish(step)

    def _matches_origin(
        self, event: BridgeEvent, origin: tuple[str, int], *, current: bool, admitted: bool
    ) -> bool:
        return (
            not self._superseded
            and current
            and (admitted or not self._confirmed)
            and (
                not isinstance(event, TurnStarted)
                or event.turn_id != origin[0]
                or event.generation == origin[1]
            )
        )

    def _project(self, event: ToolUse | ToolResult) -> OwnerWorkStep | None:
        key = event.tool_use_id
        if not key or len(key) > 256 or event.parent_tool_use_id is not None:
            return None
        before = self._steps.get(key)
        if isinstance(event, ToolUse):
            if before is not None or len(self._steps) >= MAX_OWNER_WORK_STEPS:
                return None
            step = OwnerWorkStep(
                id=str(len(self._steps) + 1), name=safe_work_name(event.name), status="running"
            )
        else:
            if before is None or before.status != "running":
                return None
            step = OwnerWorkStep(
                id=before.id, name=before.name, status="failed" if event.is_error else "completed"
            )
        self._steps[key] = step
        return step
