import sqlite3
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.external_bridge.wire import BridgeBinding
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaim,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityError,
    BridgeIdentityStore,
)

_AGENT = UUID("0190a000-0000-7000-8000-00000000f00b")
_OTHER = UUID("0190a000-0000-7000-8000-00000000f00c")
_SESSION = "00000000-0000-4000-b000-00000000f020"


def _store(tmp_path: Path) -> BridgeIdentityStore:
    secrets = count()
    return BridgeIdentityStore(
        ensure_host_db(tmp_path), False, lambda: f"fixture-{next(secrets)}", Lock()
    )


def _claim(session: str = _SESSION) -> BridgeClaim:
    return BridgeClaim(provider="claude_code", native_session_id=session, label="Bridge")


def _bind(store: BridgeIdentityStore, agent: UUID, claim: BridgeClaim) -> BridgeBinding:
    with host_db_connection(store.host_db) as conn:
        store.bind(conn, agent, claim)
    binding = store.active_binding(agent)
    assert binding is not None
    return binding


def test_a_session_holds_one_agent_until_it_is_revoked(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.claimed(_claim()) is None
    with pytest.raises(PermissionError, match="claim_identity"):
        store.require_active(_AGENT)

    binding = _bind(store, _AGENT, _claim())
    assert store.claimed(_claim()) == binding == store.active_binding(_AGENT)
    store.require_active(_AGENT)
    store.authorize(binding)
    with pytest.raises(sqlite3.IntegrityError):
        _ = _bind(store, _OTHER, _claim())
    assert store.active_bindings() == [binding]

    assert store.revoke(binding.binding_id) == _AGENT
    assert (store.claimed(_claim()), store.active_bindings()) == (None, [])
    with pytest.raises(BridgeIdentityError) as revoked:
        store.authorize(binding)
    assert revoked.value.status == 403
    again = _bind(store, _AGENT, _claim())
    assert (again.generation, again.binding_id != binding.binding_id) == (2, True)


def test_a_stale_scope_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    binding = _bind(store, _AGENT, _claim())
    with pytest.raises(BridgeIdentityError) as stale:
        store.authorize(binding.model_copy(update={"generation": 9}))
    assert (stale.value.status, stale.value.code) == (409, "generation_mismatch")
    with pytest.raises(BridgeIdentityError) as foreign:
        store.authorize(binding.model_copy(update={"binding_id": "f" * 32}))
    assert foreign.value.status == 403


def test_only_an_accepted_token_is_admitted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(BridgeIdentityError) as denied:
        store.require_token("machine")
    assert denied.value.status == 401
    store.accept_token("machine")
    store.accept_token("machine")
    store.require_token("machine")
    assert (store.admits("machine"), store.admits("other")) == (True, False)


@pytest.mark.parametrize(
    "bad",
    [
        {"label": ""},
        {"label": "bad\nlabel"},
        {"native_session_id": "current"},
        {"native_session_id": _SESSION.upper()},
        {"provider": "meiva"},
        {"agent_uuid": str(_AGENT)},
    ],
)
def test_claim_rejects_what_does_not_name_a_session(bad: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        _ = BridgeClaim.model_validate({**_claim().model_dump(), **bad})
