"""The per-Agent settings MMH composes an input from."""

from dataclasses import dataclass
from pathlib import Path

from base.host.env.agent_slices import AgentSlices
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials, read_credentials_file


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
