"""Wire contracts for creating a top-level Agent from the browser UI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, BeforeValidator, ConfigDict, Field

from base.api_contracts.host.transport.web.submissions import LabelText
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import AgentAlias, UnavailableHosts


def _agent_harness(value: object) -> object:
    if isinstance(value, str):
        return Harness(value)
    return value


type CreateAgentHarness = Annotated[Harness, BeforeValidator(_agent_harness)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class CreateAgentModelOption(_Strict):
    """One selectable model and its probed reasoning-effort ladder."""

    id: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    reasoning_effort_options: tuple[str, ...] = ()
    reasoning_effort_default: str | None = None
    missing_credential: str | None = None
    """The provider credential that this model needs and the host does not have."""


class CreateAgentHarnessOption(_Strict):
    """Launchability and probed models for one harness on one host."""

    harness: CreateAgentHarness
    launchable: bool
    reason: str | None = None
    models: tuple[CreateAgentModelOption, ...] = ()


class CreateAgentMachineOptions(_Strict):
    """One host's own create-agent capability snapshot (used on the peer wire)."""

    node: Annotated[str, Field(min_length=1, max_length=128)]
    state: Literal["responding", "unavailable"]
    harnesses: tuple[CreateAgentHarnessOption, ...] = ()
    error: str | None = None


class CreateAgentMachineRow(_Strict):
    """One machine entry in the browser's create-agent options response."""

    node: Annotated[str, Field(min_length=1, max_length=128)]
    local: bool
    state: Literal["responding", "unavailable"]
    harnesses: tuple[CreateAgentHarnessOption, ...] = ()
    error: str | None = None


class CreateAgentOptionsSnapshot(_Strict):
    """Machines, harnesses, models, and effort options returned to the browser."""

    machines: tuple[CreateAgentMachineRow, ...]
    unavailable_hosts: UnavailableHosts = ()


class CreateAgentSubmission(_Strict):
    """User request to create a new top-level Agent on a selected host."""

    machine: Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
    harness: CreateAgentHarness
    model: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    reasoning_effort: Annotated[str, Field(min_length=1, max_length=64, pattern=r"\S")] | None = (
        None
    )
    label: LabelText = ""


class PeerCreateAgentRequest(_Strict):
    """Authenticated peer request forwarding a user create-agent submission."""

    ingress: Annotated[str, Field(min_length=1, max_length=128)]
    submission: CreateAgentSubmission


class CreateAgentResult(_Strict):
    """Created Agent identity returned after durable registration and activation."""

    agent: UUID7
    alias: AgentAlias | None
    node: Annotated[str, Field(min_length=1, max_length=128)]
    harness: CreateAgentHarness
    model: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    reasoning_effort: str | None = None
    label: str | None = None
