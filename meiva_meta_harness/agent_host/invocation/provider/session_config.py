from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.arp.events import RateLimitObserved
from meiva.support.credentials import CREDENTIAL_NAMES
from meiva_meta_harness.agent_host.invocation.host_local import ExternalHarnessHandoff
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import PromptSettings

from .sdk_tools import HostToolLaunch

type ClaudeRateLimitObserver = Callable[[RateLimitObserved], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class HostHarnessConfig:
    harness: Harness
    workspace: Path
    environ: Mapping[str, str] = field(repr=False)
    executable: Path
    provider_home: Path
    model: str | None = None
    reasoning_effort: str | None = None
    tools: HostToolLaunch | None = None
    observe_claude_rate_limit: ClaudeRateLimitObserver | None = None
    harness_skip_permissions: bool = False
    external_handoff: ExternalHarnessHandoff | None = None
    display_to_user: bool = True
    # The live parent environment the provider SDK would merge under the explicit session
    # mapping; the composition root supplies it once and the closure blanks every key outside
    # the closed recipe (Claude). Empty means no parent merge to close.
    parent_environ: Mapping[str, str] = field(default=MappingProxyType({}), repr=False)
    meiva_home: Path | None = None
    input_settings: PromptSettings | None = None
    label: str | None = None

    def record_provider_home(self, harness: str) -> Path | None:
        if harness == self.harness.value:
            return self.provider_home
        handoff = self.external_handoff
        return (
            handoff.from_provider_home
            if handoff is not None and harness == handoff.from_harness
            else None
        )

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
