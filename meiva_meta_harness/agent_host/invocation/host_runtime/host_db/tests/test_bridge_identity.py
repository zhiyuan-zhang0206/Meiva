import sqlite3
from contextlib import closing
from hashlib import sha256
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.boundary.untyped import object_sequence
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

# The bridge tables of host.db version 3, before a session could claim its own identity.
_V3 = """
CREATE TABLE bridge_clients (
    client_id TEXT PRIMARY KEY,
    agent_uuid TEXT NOT NULL,
    model_token_digest TEXT NOT NULL UNIQUE,
    daemon_token_digest TEXT NOT NULL UNIQUE,
    CHECK (model_token_digest <> daemon_token_digest)
) STRICT;
CREATE TABLE bridge_claim_grants (
    grant_digest TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES bridge_clients(client_id),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    pairing_verifier BLOB NOT NULL CHECK (length(pairing_verifier) = 32),
    expires_at REAL NOT NULL
) STRICT;
CREATE TABLE bridge_bindings (
    binding_id TEXT PRIMARY KEY CHECK (length(binding_id) = 32),
    client_id TEXT NOT NULL REFERENCES bridge_clients(client_id),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    pairing_verifier BLOB NOT NULL CHECK (length(pairing_verifier) = 32),
    claim_digest TEXT UNIQUE REFERENCES bridge_claim_grants(grant_digest),
    operation_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending_bridge', 'active', 'revoked')),
    UNIQUE(client_id, operation_key),
    UNIQUE(agent_uuid, generation)
) STRICT;
CREATE UNIQUE INDEX bridge_bindings_current ON bridge_bindings(agent_uuid) WHERE state <> 'revoked';
CREATE UNIQUE INDEX bridge_native_current ON bridge_bindings(provider, native_session_id)
    WHERE state <> 'revoked';
PRAGMA user_version = 3;
"""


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


def _bridge_schema(database: Path) -> list[object]:
    with closing(sqlite3.connect(database)) as conn:
        return list(
            object_sequence(
                conn.execute(
                    "SELECT name, replace(replace(sql, char(10), ''), ' ', '') FROM sqlite_schema "
                    "WHERE tbl_name IN ('bridge_bindings', 'local_mcp_tokens') AND sql NOT NULL "
                    "ORDER BY name"
                ).fetchall()
            )
        )


def test_version_3_keeps_live_bindings_and_their_model_tokens(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    live, retired, unused = (sha256(name.encode()).hexdigest() for name in ("live", "old", "idle"))
    binding, gone = "a" * 32, "b" * 32
    with closing(sqlite3.connect(state / "host.db")) as conn, conn:
        _ = conn.executescript(_V3)
        _ = conn.executemany(
            "INSERT INTO bridge_clients VALUES (?, ?, ?, ?)",
            [
                ("live", str(_AGENT), live, "d1"),
                ("retired", str(_OTHER), retired, "d2"),
                ("unused", str(_OTHER), unused, "d3"),
            ],
        )
        _ = conn.execute(
            "INSERT INTO bridge_claim_grants VALUES ('g', 'live', ?, 'antigravity', ?, ?, 0)",
            (str(_AGENT), _SESSION, b"p" * 32),
        )
        _ = conn.executemany(
            "INSERT INTO bridge_bindings VALUES (?, ?, ?, 'antigravity', ?, 1, ?, ?, 'op', ?)",
            [
                (binding, "live", str(_AGENT), _SESSION, b"p" * 32, "g", "active"),
                (gone, "retired", str(_OTHER), _SESSION, b"p" * 32, None, "revoked"),
            ],
        )

    store = _store(state)
    kept = store.active_binding(_AGENT)
    assert kept is not None
    assert (kept.binding_id, kept.generation, kept.provider, kept.native_session_id) == (
        binding,
        1,
        "antigravity",
        _SESSION,
    )
    assert store.active_bindings() == [kept]
    assert [store.admits(name) for name in ("live", "old", "idle")] == [True, False, False]
    assert _bridge_schema(store.host_db) == _bridge_schema(ensure_host_db(tmp_path / "fresh"))
