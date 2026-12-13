from collections.abc import Mapping
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    PinnedWorkspaceRead,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig

from .config import AgentConfig, NodeConfig, require_executable, require_external_directory


def harness_config(
    config: NodeConfig,
    home: Path,
    entry: AgentConfig,
    environ: Mapping[str, str],
    *,
    managed_claude_credentials: bool = False,
) -> OwnerHarnessConfig:
    executable, provider_home = config.provider_for(entry)
    return OwnerHarnessConfig(
        harness=entry.harness,
        workspace=require_external_directory(entry.workspace, home=home),
        environ=environ,
        executable=require_executable(executable),
        provider_home=require_external_directory(provider_home, home=home),
        model=entry.model,
        reasoning_effort=entry.reasoning_effort,
        sdk_disable=entry.sdk_disable,
        user_delivery_mode="prefix" if entry.user_delivery_mode == "prefix" else "naive",
        codex_workspace_tools=entry.codex_workspace_tools,
        managed_claude_credentials=managed_claude_credentials
        and entry.harness is Harness.CLAUDE_CODE,
        antigravity_workspace_reads={
            name: PinnedWorkspaceRead(read.path, bytes.fromhex(read.sha256))
            for name, read in entry.antigravity_workspace_reads.items()
        },
    )
