# meiva:link agent/docs/agent-runtime/agent-runtime.md

from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

WORKSPACE_TRANSFER_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class WorkspaceGeneration:
    transfer_id: str
    state: Literal["pending", "ready"]
    harnesses: tuple[str, ...] = ()

    def matches_ready(self, transfer_id: str, *, harnesses: list[str] | None = None) -> bool:
        return (
            self.transfer_id == transfer_id
            and self.state == "ready"
            and (harnesses is None or set(self.harnesses) == set(harnesses))
        )


def read_workspace_generation(marker: Path) -> WorkspaceGeneration | None:
    try:
        lines = marker.read_text(encoding="ascii").splitlines()
    except FileNotFoundError:
        return None
    if len(lines) < 2 or not WORKSPACE_TRANSFER_ID.fullmatch(lines[0]):
        raise ValueError("invalid local workspace generation")
    state = lines[1]
    match state:
        case "pending" | "ready":
            return WorkspaceGeneration(lines[0], state, tuple(lines[2:]))
        case _:
            raise ValueError("invalid local workspace generation state")


@contextmanager
def lock_workspace_generation_marker(
    *, home: Path, agent_id: int, blocking: bool = True
) -> Generator[Path]:
    state = home / "transfer-generations"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state / f"{agent_id}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield state / str(agent_id)
    finally:
        os.close(fd)
