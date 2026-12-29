"""The per-Agent settings MMHR composes an input from."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.host.env.credentials import NO_CREDENTIALS, HostCredentials, read_credentials_file


@dataclass(frozen=True, slots=True)
class PromptSettings:
    slices: AgentSlices
    credentials_file: Path | None
    credentials_uid: int

    def credentials(self) -> HostCredentials:
        """The Host's credentials, read per use so a rotated key applies at once."""
        if self.credentials_file is None:
            return NO_CREDENTIALS
        return read_credentials_file(self.credentials_file, uid=self.credentials_uid)


class AgentProfile(Protocol):
    """What MMHR reads about an Agent to compose its context, whichever harness runs it."""

    @property
    def harness(self) -> Harness: ...

    @property
    def model(self) -> str | None: ...

    @property
    def reasoning_effort(self) -> str | None: ...

    @property
    def label(self) -> str | None: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def user_home(self) -> Path: ...

    @property
    def meiva_home(self) -> Path: ...

    @property
    def settings(self) -> PromptSettings: ...

    @property
    def reports_steps(self) -> bool:
        """Whether the Agent has a step list to keep up to date."""
        ...
