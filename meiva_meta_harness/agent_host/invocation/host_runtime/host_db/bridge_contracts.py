"""Control-plane requests and results for Local Bridge admission."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BindingId, BridgeBinding, BridgeWire, NativeKey
from base.api_contracts.web.submissions import RequiredLabel

type BindingState = Literal["pending_bridge", "active", "revoked"]
type Identifier = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class ProvisionBridgeClient(BridgeWire):
    agent_uuid: Identifier


class BridgeClientCredentials(BaseModel):
    client_id: str
    agent_uuid: str
    model_token: str = Field(repr=False)
    daemon_token: str = Field(repr=False)


class IssueBridgeGrant(BridgeWire):
    client_id: Identifier
    provider: Annotated[Harness, Field(strict=False)]
    native_session_id: NativeKey


class BridgeGrant(BaseModel):
    claim_grant: str = Field(repr=False)
    pairing: str = Field(repr=False)
    expires_at: float


class BridgeClaim(BridgeWire):
    agent_uuid: Identifier
    provider: Annotated[Harness, Field(strict=False)]
    native_session_id: NativeKey
    claim_grant: Identifier = Field(repr=False)
    operation_key: Identifier
    label: RequiredLabel


def _unset(value: object) -> bool:
    return value is None


class BridgeClaimResult(BridgeBinding):
    state: BindingState
    workspace: str | None = Field(default=None, exclude_if=_unset)


class RevokeBridgeBinding(BridgeWire):
    binding_id: BindingId
