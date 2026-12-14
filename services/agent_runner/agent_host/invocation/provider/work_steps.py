from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerWorkName

_PUBLIC_NAMES: dict[str, OwnerWorkName] = {
    "read": "Read file",
    "read_file": "Read file",
    "view_file": "Read file",
    "glob": "Search",
    "grep": "Search",
    "find_by_name": "Search",
    "grep_search": "Search",
    "bash": "Run command",
    "command": "Run command",
    "run_command": "Run command",
    "exec_command": "Run command",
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
}


def safe_work_name(name: str) -> OwnerWorkName:
    if len(name) > 256:
        return "Tool"
    normalized = name.casefold()
    if normalized.startswith(("mcp__", "mcp:")):
        return "Use MCP tool"
    return _PUBLIC_NAMES.get(normalized, "Tool")
