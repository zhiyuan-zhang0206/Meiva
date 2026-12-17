from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

from base.agents.context.browser_identity import BrowserAuthority


@dataclass(frozen=True)
class HostExecAttachment:
    socket: Path
    register: Callable[[int], AbstractContextManager[None]]


@dataclass(frozen=True)
class ParentFacts:
    environ: Mapping[str, str]
    cwd: Path
    executable: str
    source_root: Path | None
    editable_roots: tuple[Path, ...]
    node: str
    browser_authority: BrowserAuthority | None = None
    host_sdk: HostExecAttachment | None = None
