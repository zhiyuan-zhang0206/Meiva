from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
from typing import Protocol
from uuid import UUID

from base.agents.to_user.host_links import LinkedFilePolicy
from base.clock import Clock
from base.host.system.process_supervisor import ProcessSupervisor
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.browser_http.server import BrowserListenerConfig

from ...host_turn import HostTurnExecutor
from ...host_turn_types import HostTurnInput, HostTurnResult
from ..capabilities.schedule_engine import ScheduleLaunch
from ..config import AgentConfig, NodeConfig
from ..sdk.host_sdk import HostSDKServer


class MeivaHarnessTurn(Protocol):
    async def execute(
        self,
        executor: HostTurnExecutor,
        request: HostTurnInput,
        *,
        home: Path,
        clock: Clock,
        sdk: HostSDKServer | None,
    ) -> HostTurnResult: ...


@dataclass(slots=True)
class NativeFallbacks:
    build: Callable[[AgentConfig], MeivaHarnessTurn | None]
    graphs: dict[UUID, MeivaHarnessTurn] = field(default_factory=dict[UUID, MeivaHarnessTurn])

    def prepare(self, entry: AgentConfig) -> bool:
        graph = self.build(entry)
        if graph is None:
            return False
        self.graphs[entry.agent] = graph
        return True


@dataclass(frozen=True, slots=True)
class HostProcess:
    config: NodeConfig
    image: LoadedCommit
    local_token_digest: str
    environ: Mapping[str, str] = field(repr=False)
    darwin: bool
    clock: Clock
    schedules: ScheduleLaunch
    euid: int
    pid: int
    native: Mapping[UUID, MeivaHarnessTurn]
    read_nonce: Callable[[], str] | None = None
    managed_claude_credentials: bool = False
    linked_files: LinkedFilePolicy | None = None
    browser: BrowserListenerConfig | None = None
    user_home: Path = field(kw_only=True)
    config_path: Path | None = None
    system_timezone: str | tzinfo | None = None
    input_environ: Mapping[str, str] = field(default_factory=dict[str, str], repr=False)
    native_fallbacks: NativeFallbacks | None = None
    supervisor: ProcessSupervisor = field(kw_only=True)
