from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BridgeBinding
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaim,
    BridgeClaimResult,
    IssueBridgeGrant,
    ProvisionBridgeClient,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityError,
    BridgeIdentityStore,
)

_AGENT = UUID("0190a000-0000-7000-8000-00000000f00b")


def _store(tmp_path: Path, times: list[datetime]) -> BridgeIdentityStore:
    secrets = count()
    return BridgeIdentityStore(
        ensure_host_db(tmp_path),
        False,
        lambda: times[-1],
        lambda: f"fixture-credential-{next(secrets)}",
        Lock(),
        {_AGENT: Harness.ANTIGRAVITY},
    )


def _issue(client_id: str, session: str) -> IssueBridgeGrant:
    return IssueBridgeGrant(
        client_id=client_id,
        provider=Harness.ANTIGRAVITY,
        native_session_id=session,
    )


def _request(
    session: str, grant: str, key: str = "operation", label: str = "Bridge"
) -> BridgeClaim:
    return BridgeClaim(
        agent_uuid=str(_AGENT),
        provider=Harness.ANTIGRAVITY,
        native_session_id=session,
        claim_grant=grant,
        operation_key=key,
        label=label,
    )


def _activate(
    store: BridgeIdentityStore, binding: BridgeBinding, daemon: str, pairing: str
) -> None:
    with store.commit_gate:
        store.authorize(binding, store.daemon_principal(daemon), pairing)


def test_claim_replay_confirm_revoke_and_regrant(tmp_path: Path) -> None:
    store = _store(tmp_path, [datetime(2026, 12, 20, tzinfo=UTC)])
    credentials = store.provision(ProvisionBridgeClient(agent_uuid=str(_AGENT)))
    grant = store.issue(_issue(credentials.client_id, "native-a"))
    request = _request("native-a", grant.claim_grant)
    first, created = store.claim_with_status(credentials.client_id, request)
    assert created is True
    assert first.state == "pending_bridge"
    replay, replay_created = store.claim_with_status(credentials.client_id, request)
    assert replay == first
    assert replay_created is False
    assert store.active_binding(_AGENT) is None
    with pytest.raises(BridgeIdentityError, match="Revoke"):
        _ = store.issue(_issue(credentials.client_id, "native-b"))

    _activate(store, first, credentials.daemon_token, grant.pairing)
    store.require_active(credentials.client_id, _AGENT)
    current = store.claim(credentials.client_id, request)
    assert current.binding_id == first.binding_id
    assert current.generation == first.generation == 1
    assert current.state == "active"

    assert store.revoke(first.binding_id) == _AGENT
    with pytest.raises(BridgeIdentityError) as revoked:
        _activate(store, first, credentials.daemon_token, grant.pairing)
    assert (revoked.value.status, revoked.value.code) == (409, "generation_mismatch")
    assert store.claim(credentials.client_id, request).state == "revoked"
    with pytest.raises(PermissionError):
        store.require_active(credentials.client_id, _AGENT)

    replacement = store.issue(_issue(credentials.client_id, "native-b"))
    with pytest.raises(BridgeIdentityError, match="different claim"):
        _ = store.claim(credentials.client_id, _request("native-b", replacement.claim_grant))
    second = store.claim(
        credentials.client_id,
        _request("native-b", replacement.claim_grant, "operation-2"),
    )
    assert second.generation == 2
    assert second.binding_id != first.binding_id


def test_grant_scope_expiry_and_credential_separation(tmp_path: Path) -> None:
    times = [datetime(2026, 12, 20, tzinfo=UTC)]
    store = _store(tmp_path, times)
    model = store.provision(ProvisionBridgeClient(agent_uuid=str(_AGENT)))
    stranger = store.provision(ProvisionBridgeClient(agent_uuid=str(_AGENT)))
    grant = store.issue(_issue(model.client_id, "native"))
    assert store.local_principal(model.daemon_token) is None
    assert store.local_principal(model.model_token) == (model.client_id, str(_AGENT))
    with pytest.raises(BridgeIdentityError) as wrong_surface:
        _ = store.daemon_principal(model.model_token)
    assert wrong_surface.value.status == 401
    with pytest.raises(BridgeIdentityError, match="invalid, expired or consumed"):
        _ = store.claim(stranger.client_id, _request("native", grant.claim_grant))
    with pytest.raises(BridgeIdentityError, match="invalid, expired or consumed"):
        _ = store.claim(model.client_id, _request("other-session", grant.claim_grant))
    times.append(times[-1] + timedelta(seconds=301))
    with pytest.raises(BridgeIdentityError, match="invalid, expired or consumed"):
        _ = store.claim(model.client_id, _request("native", grant.claim_grant))

    refreshed = store.issue(_issue(model.client_id, "native"))
    unpaired = store.claim(model.client_id, _request("native", refreshed.claim_grant))
    with pytest.raises(BridgeIdentityError) as unpaired_err:
        _activate(store, unpaired, model.daemon_token, grant.pairing)
    assert unpaired_err.value.status == 403
    assert store.active_binding(_AGENT) is None


@pytest.mark.parametrize(
    "label",
    [None, "", "   ", "bad\nlabel", "x" * 257],
)
def test_bridge_claim_rejects_missing_or_invalid_label(label: object) -> None:
    base: dict[str, object] = {
        "agent_uuid": str(_AGENT),
        "provider": Harness.ANTIGRAVITY,
        "native_session_id": "native",
        "claim_grant": "grant",
        "operation_key": "op",
    }
    with pytest.raises(ValidationError):
        _ = BridgeClaim.model_validate(base)
    with pytest.raises(ValidationError):
        _ = BridgeClaim.model_validate({**base, "label": label})


def test_bridge_identity_require_provisioned_and_claim_workspace_serialization(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, [datetime(2026, 12, 20, tzinfo=UTC)])
    assert store.require_provisioned(str(_AGENT)) == _AGENT
    with pytest.raises(BridgeIdentityError) as bad_uuid:
        _ = store.require_provisioned("not-a-uuid")
    assert bad_uuid.value.status == 400
    with pytest.raises(BridgeIdentityError) as unknown:
        _ = store.require_provisioned("0190a000-0000-786b-88aa-ca6b53e72d3d")
    assert unknown.value.status == 403
    without_ws = BridgeClaimResult(
        agent_uuid=_AGENT,
        binding_id="a" * 32,
        generation=1,
        provider="antigravity",
        native_session_id="native",
        state="pending_bridge",
    )
    assert "workspace" not in without_ws.model_dump(mode="json")
    ws = str(tmp_path / "ws")
    with_ws = without_ws.model_copy(update={"workspace": ws})
    assert with_ws.model_dump(mode="json")["workspace"] == ws
