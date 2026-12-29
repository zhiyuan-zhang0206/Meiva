"""The dependencies of one Agent SDK process or execution."""

from __future__ import annotations

import enum
import random
from collections.abc import Callable, Mapping, Sized
from dataclasses import dataclass, field, fields
from pathlib import Path

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.api_contracts.runtime.execution.operation_ids import OperationIds
from base.api_contracts.runtime.machine_identity import MachineIdentityReader
from base.clock import Clock
from base.clock.ids import new_uuid
from base.host.boundary.untyped import object_mapping
from base.paths import agent_workspace_path

from .clients import ClientSet
from .tally import SdkCallTally


# Render handles by type and collections by size. A variable's value can contain credentials.
def _printed_value(value: object) -> str:
    if value is None:
        return "None"
    if isinstance(value, Sized) and not isinstance(value, str | bytes):
        return f"<{len(value)} entries>"
    if isinstance(value, (bool, int, float, enum.Enum, Path)):
        return repr(value)
    return f"<{type(value).__name__}>"


@dataclass(frozen=True)
class MeivaContext:
    """Identity, process roots, clients and call state exposed through meiva.context."""

    identity: AgentIdentity | None = None
    harness: Harness = Harness.MEIVA
    host_identity: MachineIdentityReader | None = None
    clock_factory: Callable[[], Clock] | None = None
    user_home: Path | None = None
    meiva_home: Path | None = None
    host_home: Path | None = None
    environ: Mapping[str, str] | None = None
    rng: random.Random | None = None
    exec_model: str | None = field(default=None, kw_only=True)
    clients: ClientSet = field(default_factory=ClientSet)
    sdk_calls: SdkCallTally | None = None
    operation_ids: OperationIds | None = None

    def require_host_identity(self) -> MachineIdentityReader:
        """Read this root's machine owner; partial contexts fail without a fallback."""
        if self.host_identity is None:
            raise RuntimeError(
                "this MeivaContext carries no MachineIdentityReader (ctx.machine is None)"
            )
        return self.host_identity

    def require_clock(self) -> Clock:
        """Read the process owner's current clock; a partial context fails at first use."""
        if self.clock_factory is None:
            raise RuntimeError("this MeivaContext carries no clock factory")
        return self.clock_factory()

    def require_user_home(self) -> Path:
        if self.user_home is None:
            raise RuntimeError("this MeivaContext carries no user home")
        return self.user_home

    # meiva:note
    # Read the Meiva home the root recorded; a partial context fails at first use, with no
    # fallback to resolving the home from the environment.
    def require_meiva_home(self) -> Path:
        if self.meiva_home is None:
            raise RuntimeError("this MeivaContext carries no Meiva home")
        return self.meiva_home

    # meiva:note
    # Read the random source the root recorded; a partial context fails at first use, with no
    # fallback to a generator of its own.
    def require_rng(self) -> random.Random:
        if self.rng is None:
            raise RuntimeError("this MeivaContext carries no random generator")
        return self.rng

    def agent_workspace(self) -> Path:
        """The canonical workspace of this process's Agent."""
        agent = self.require_identity().agent_id
        if agent is None:
            raise RuntimeError("this MeivaContext acts as no agent")
        return agent_workspace_path(self.require_meiva_home(), agent)

    def sdk_operation_uid(self) -> str:
        if self.operation_ids is not None:
            return str(self.operation_ids.next_uid())
        return str(new_uuid(self.require_rng()))

    def require_identity(self) -> AgentIdentity:
        """The identity of this run; a context built without one fails here."""
        if self.identity is None:
            raise RuntimeError("this MeivaContext carries no AgentIdentity (ctx.identity is None)")
        return self.identity

    def __repr__(self) -> str:
        named = {f.name for f in fields(self)}
        held = ", ".join(
            f"{name}={_printed_value(value)}"
            for name, value in object_mapping(vars(self)).items()
            if name in named
        )
        return f"MeivaContext({held})"
