from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

from base.agents.context.browser_identity import BrowserAuthority


@dataclass(frozen=True)
class OwnerExecAttachment:
    socket: Path
    register: Callable[[int], AbstractContextManager[None]]


@dataclass(frozen=True)
class ParentFacts:
    environ: Mapping[str, str]
    cwd: Path
    executable: str
    source_root: Path | None
    editable_roots: tuple[Path, ...]
    browser_authority: BrowserAuthority | None = None
    owner_sdk: OwnerExecAttachment | None = None
