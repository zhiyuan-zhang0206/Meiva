import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
from uuid import UUID

from base.clock import Clock
from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import LoadedCommit
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials
from meiva_meta_harness.browser_http.server import BrowserListenerConfig
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.host.system.process_supervisor import ProcessSupervisor

from ...external.meiva_harness_config import MeivaHarnessConfig
from ..capabilities.schedule_engine import ScheduleLaunch
from ..config import AgentConfig, HostConfig


@dataclass(slots=True)
class MeivaHarnessConfigs:
    """The launch configuration of each Agent while it runs on the built-in Meiva Harness,
    prepared when the host provisions it, when it is born, or when it switches to Meiva."""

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
    read_nonce: Callable[[], str] | None = None
    linked_files: LinkedFilePolicy | None = None
    browser: BrowserListenerConfig | None = None
    homes: ProcessHomes = field(kw_only=True)
    rng: random.Random = field(kw_only=True, repr=False)
    config_path: Path | None = None
    system_timezone: str | tzinfo | None = None
    credentials: HostCredentials = NO_CREDENTIALS
    meiva_harness: MeivaHarnessConfigs = field(kw_only=True)
    supervisor: ProcessSupervisor = field(kw_only=True)
    local_token: str | None = field(default=None, repr=False)

    # None when the system's zone has no IANA name.
    @property
    def timezone_name(self) -> str | None:
        return self.system_timezone if isinstance(self.system_timezone, str) else None

    @property
    def user_home(self) -> Path:
        return self.homes.user_home
