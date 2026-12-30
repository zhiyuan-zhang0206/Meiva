# meiva:note
# The environment a new shell session starts with, as a function of the machine facts a root read once.
# meiva:link meiva/shell/docs/shell.md
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.host.env.agent_env import AGENT_ID_ENV, MEIVA_WORKSPACE_ENV


@dataclass(frozen=True)
class SessionHost:
    checkout: Path
    launch_facts: Mapping[str, str]
    workspace: Path | None = None


def session_environment(
    host: SessionHost, *, activate_venv: bool, agent_id: UUID | None
) -> dict[str, str]:
    """Supply the owner and activate the checkout only for sessions inside it."""
    env = dict(host.launch_facts)
    if not activate_venv:
        _ = env.pop("VIRTUAL_ENV", None)
    if agent_id is None:
        _ = env.pop(AGENT_ID_ENV, None)
    else:
        env[AGENT_ID_ENV] = str(agent_id)
    if agent_id is None or host.workspace is None:
        _ = env.pop(MEIVA_WORKSPACE_ENV, None)
    else:
        env[MEIVA_WORKSPACE_ENV] = str(host.workspace)
    return env
