from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.harness.arp.events import RateLimitObserved
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.env.credential_contract import CREDENTIAL_NAMES
from mmhr.agent_host.invocation.provider.prompt_settings import PromptSettings

from .sdk_tools import HostToolLaunch

type ClaudeRateLimitObserver = Callable[[RateLimitObserved], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class HostHarnessConfig:
    harness: Harness
    workspace: Path
    environ: Mapping[str, str] = field(repr=False)
    executable: Path
    provider_home: Path
    meiva_home: Path = field(kw_only=True)
    settings: PromptSettings = field(kw_only=True)
    model: str | None = None
    reasoning_effort: str | None = None
    tools: HostToolLaunch | None = None
    observe_claude_rate_limit: ClaudeRateLimitObserver | None = None
    harness_skip_permissions: bool = False
    display_to_user: bool = True
    label: str | None = None
    # The desktop services this node's `host.json` deploy section runs, whether or not up right now.
    shared_browser: bool = False
    computer_service: bool = False
    fork_from_session_id: str | None = None
    bridge_mcp_urls: tuple[str, ...] = ()

    @property
    def user_home(self) -> Path:
        return Path(self.environ["HOME"])

    @property
    def reports_steps(self) -> bool:
        return self.display_to_user and (self.tools is None or self.tools.may_set_steps)

    def record_provider_home(self, harness: str) -> Path | None:
        return self.provider_home if harness == self.harness.value else None

    def __post_init__(self) -> None:
        if not isinstance(self.harness, Harness) or self.harness is Harness.MEIVA:
            raise ValueError("A host harness must be an external harness")
        if self.observe_claude_rate_limit is not None and self.harness is not Harness.CLAUDE_CODE:
            raise ValueError("Claude rate limit observation requires Claude Code")
        for path in (self.workspace, self.executable, self.provider_home):
            if not path.is_absolute():
                raise ValueError("Host harness paths must be absolute")
        if not Path(self.environ.get("HOME", "")).is_absolute():
            raise ValueError("Host harness requires an explicit absolute HOME")
        leaked = sorted(set(self.environ) & CREDENTIAL_NAMES)
        if leaked:
            raise ValueError(f"Host harness environment carries credentials: {leaked}")


def validate_directories(config: HostHarnessConfig) -> None:
    if config.workspace.resolve(strict=True) != config.workspace or not config.workspace.is_dir():
        raise ValueError("Host harness workspace must be an existing canonical directory")
    if not config.provider_home.is_dir():
        raise ValueError("Host harness provider home must be an existing directory")
