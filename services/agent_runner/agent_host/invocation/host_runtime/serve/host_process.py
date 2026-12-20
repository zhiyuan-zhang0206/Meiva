from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
from uuid import UUID

from base.agents.to_user.host_links import LinkedFilePolicy
from base.clock import Clock
from base.host.credentials import NO_CREDENTIALS, HostCredentials
from base.host.env.processes import ProcessHomes
from base.host.system.process_supervisor import ProcessSupervisor
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.browser_http.server import BrowserListenerConfig

from ...external.meiva_harness_config import MeivaHarnessConfig
from ..capabilities.memory import EmbeddingLocator
from ..capabilities.schedule_engine import ScheduleLaunch
from ..config import AgentConfig, HostConfig


@dataclass(slots=True)
class MeivaHarnessFallbacks:
    build: Callable[[AgentConfig], MeivaHarnessConfig | None]
    configs: dict[UUID, MeivaHarnessConfig] = field(default_factory=dict[UUID, MeivaHarnessConfig])

    def prepare(self, entry: AgentConfig) -> bool:
        config = self.build(entry)
        if config is None:
            return False
        self.configs[entry.agent] = config
        return True


@dataclass(frozen=True, slots=True)
class HostProcess:
    config: HostConfig
    image: LoadedCommit
    local_token_digest: str
    environ: Mapping[str, str] = field(repr=False)
    darwin: bool
    clock: Clock
    schedules: ScheduleLaunch
    euid: int
    pid: int
    meiva_harness: Mapping[UUID, MeivaHarnessConfig]
    read_nonce: Callable[[], str] | None = None
    linked_files: LinkedFilePolicy | None = None
    browser: BrowserListenerConfig | None = None
    homes: ProcessHomes = field(kw_only=True)
    # The live host environment, used only to close the Claude SDK merge at launch.
    parent_environ: Mapping[str, str] = field(kw_only=True, repr=False)
    config_path: Path | None = None
    system_timezone: str | tzinfo | None = None
    credentials: HostCredentials = NO_CREDENTIALS
    embedding_locator: EmbeddingLocator | None = None
    meiva_harness_fallbacks: MeivaHarnessFallbacks | None = None
    supervisor: ProcessSupervisor = field(kw_only=True)

    @property
    def user_home(self) -> Path:
        return self.homes.user_home

    def meiva_database(self, agent: UUID) -> Path | None:
        fallback = self.meiva_harness_fallbacks
        if fallback is not None and agent in fallback.configs:
            return fallback.configs[agent].database
        config = self.meiva_harness.get(agent)
        return None if config is None else config.database
