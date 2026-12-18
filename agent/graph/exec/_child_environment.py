# meiva:note
# The environment contract for exec children: the submitter's environment plus the identity and
# the two envelope paths. The Execution Host adjusts it only for its own checkout
# (`meiva_exec.decisions.unit_environment`).

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from base.host.env.agent_env import AGENT_ID_ENV


@dataclass(frozen=True)
class ChildExecution:
    agent_id: int | None
    request_path: Path
    result_path: Path


def build_child_environment(
    environ: Mapping[str, str], *, execution: ChildExecution
) -> dict[str, str]:
    env = dict(environ)
    if execution.agent_id is not None:
        env[AGENT_ID_ENV] = str(execution.agent_id)
    env["MEIVA_PROCESS_PROFILE"] = "agent"
    env["MEIVA_EXEC_REQUEST_FILE"] = str(execution.request_path)
    env["MEIVA_EXEC_RESULT_FILE"] = str(execution.result_path)
    return env
