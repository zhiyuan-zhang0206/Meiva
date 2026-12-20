"""MMH settings for the Meiva Harness prompt subprocess."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from base.host.env.agent_slices import AgentSlices


@dataclass(frozen=True, slots=True)
class PromptSettings:
    slices: AgentSlices
    executable: Path
    environment: Mapping[str, str]
    host_home: Path
    credentials_file: Path | None
    credentials_uid: int | None
