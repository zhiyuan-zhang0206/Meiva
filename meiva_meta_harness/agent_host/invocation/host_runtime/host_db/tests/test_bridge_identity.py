import sqlite3
from dataclasses import replace
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.atomic_io import write_text_atomic
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.paths import harness_sessions_dir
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
        ensure_host_db(tmp_path),
        False,
        lambda: f"fixture-{next(secrets)}",
        Lock(),
        lambda: "machine",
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
    assert again.binding_id != binding.binding_id


@pytest.mark.parametrize("harness", ["claude_code", "codex", "antigravity"])
def test_a_session_the_host_runs_cannot_be_claimed(tmp_path: Path, harness: str) -> None:
    store = _store(tmp_path)
    claim = BridgeClaim.model_validate({**_claim().model_dump(), "provider": harness})
    # A claim made before the Host refused it must not be handed back either.
    _ = _bind(store, _OTHER, claim)
    FileSessionRegistry(harness_sessions_dir(home=tmp_path)).save(
        SessionRecord(_AGENT.int, _SESSION, "/workspace", "", "", "", harness)
    )

    with pytest.raises(PermissionError, match=str(_AGENT)):
        _ = store.claimed(claim)
    with pytest.raises(PermissionError, match=str(_AGENT)):
        store.require_active(_AGENT)


def test_a_stale_scope_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    binding = _bind(store, _AGENT, _claim())
    with pytest.raises(BridgeIdentityError) as stale:
        store.authorize(binding.model_copy(update={"native_session_id": "other-session"}))
    assert (stale.value.status, stale.value.code) == (409, "binding_mismatch")
    with pytest.raises(BridgeIdentityError) as foreign:
        store.authorize(binding.model_copy(update={"binding_id": "f" * 32}))
    assert foreign.value.status == 403


def test_only_the_token_in_the_file_is_admitted(tmp_path: Path) -> None:
    path = tmp_path / "local-mcp.token"
    write_text_atomic(path, "a" * 40 + "\n", mode=0o600)
    store = replace(_store(tmp_path), local_token=lambda: path.read_text().strip())

    store.require_token("a" * 40)
    assert not store.admits("b" * 40)

    write_text_atomic(path, "b" * 40 + "\n", mode=0o600)
    with pytest.raises(BridgeIdentityError) as replaced:
        store.require_token("a" * 40)
    assert replaced.value.status == 401
    store.require_token("b" * 40)

    path.unlink()
    assert not store.admits("b" * 40)


@pytest.mark.parametrize(
    "bad",
    [
        {"label": "bad\nlabel"},
        {"native_session_id": "current"},
        {"agent_uuid": str(_AGENT)},
    ],
)
def test_claim_rejects_what_does_not_name_a_session(bad: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        _ = BridgeClaim.model_validate({**_claim().model_dump(), **bad})
