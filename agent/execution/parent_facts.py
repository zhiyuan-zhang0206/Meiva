# meiva:note
# What a submitter launches every exec child with: its environment, the working directory, the
# node name, the browser identity authority and the host SDK socket a child may call. The
# interpreter and its checkout are the Execution Host's own (`meiva_exec`).

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from base.agents.context.browser_identity import BrowserAuthority


@dataclass(frozen=True)
class ParentFacts:
    environ: Mapping[str, str]
    cwd: Path
    node: str
    browser_authority: BrowserAuthority | None = None
    host_sdk_socket: Path | None = None
