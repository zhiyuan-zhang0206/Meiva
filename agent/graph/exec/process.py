import asyncio
import random
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from agent.execution.protocol import ResultPayload
from base.agents.context import MeivaContext
from base.agents.sdk.operation_ids import ExecutionIdentity
from base.paths import exec_run_dir
from meiva_exec.client import ExecRunner

from ._child_boundary import ParentFacts, result_from_payload
from ._exec_host import RunIds, run_on_exec_host
from ._result import ExecCrashed, ExecDone, ExecResult

__all__ = [
    "ExecCrashed",
    "ExecDone",
    "ExecHostProcess",
    "ExecProcess",
    "ExecResult",
    "ParentFacts",
    "result_from_payload",
]


class ExecProcess(Protocol):
    def run(
        self,
        code: str,
        context: MeivaContext,
        cancel_event: asyncio.Event,
        *,
        state: Mapping[str, object],
        settings: Mapping[str, object],
        execution_identity: ExecutionIdentity | None = None,
    ) -> Awaitable[tuple[ExecResult, ResultPayload | None]]: ...


# meiva:note
# The production exec process: each call is one `exec_run` unit of the Execution Host, submitted
# over `runner` (the agent's E8 connection) and launched from the parent facts it was
# constructed with. Each call draws the identities of its unit and of its request and result
# envelopes from `rng`, which the composition root builds (a CSPRNG in production).
@dataclass(frozen=True)
class ExecHostProcess:
    parent: ParentFacts
    rng: random.Random
    runner: ExecRunner

    # meiva:note
    # Capture inner limits before the caller's shield reads its outer timeout.
    # An async method body would defer these reads until after task scheduling.
    # meiva:link agent/graph/exec/docs/process.md
    def run(
        self,
        code: str,
        context: MeivaContext,
        cancel_event: asyncio.Event,
        *,
        state: Mapping[str, object],
        settings: Mapping[str, object],
        execution_identity: ExecutionIdentity | None = None,
    ) -> Awaitable[tuple[ExecResult, ResultPayload | None]]:
        return run_on_exec_host(
            code,
            context,
            cancel_event,
            context.require_agent().sandbox.exec_timeout_seconds,
            accumulation_max_chars=context.require_agent().read(
                "sandbox", "exec_output_accumulation_max_chars"
            ),
            parent=self.parent,
            runner=self.runner,
            exec_dir=exec_run_dir(context.require_meiva_home()),
            ids=RunIds(*(UUID(int=self.rng.getrandbits(128), version=4) for _ in range(3))),
            state=state,
            settings=settings,
            execution_identity=execution_identity,
        )
