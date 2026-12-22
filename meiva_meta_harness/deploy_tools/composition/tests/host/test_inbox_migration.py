"""What the previous release's message rows become."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_kind import InboxKind
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_5 import (
    downgrade_to_version_5,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_6 import (
    downgrade_to_version_6,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts, read_receipt
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")
_PEER = "agent:0190a000-0000-7000-8000-000000000002"
_REPLY = '{"source":"reply"}'
_ROWS = (
    # id, principal, operation key, old kind, payload, expected kind
    (1, "user:c", "a", "chat", None, InboxKind.USER),
    (2, "user:c", "b", "chat", _REPLY, InboxKind.QUESTION_ANSWER),
    (3, _PEER, "c", "message", None, InboxKind.PEER),
    (4, _PEER, "schedule:x:4:t", "chat", None, InboxKind.SCHEDULE),
    (5, "machine-schedule:air", "schedule:node:8:t", "chat", None, InboxKind.SCHEDULE),
    (6, "external:mcp", "d", "chat", None, InboxKind.PEER),
    (7, "system", "reply-visibility:x", "chat", None, InboxKind.REPLY_VISIBILITY),
    (8, "system", "shell-bg-complete:5", "chat", None, InboxKind.BACKGROUND_TASK),
    (9, "system", "restart-note:x", "chat", None, InboxKind.SYSTEM_NOTICE),
    (10, "system", "harness-switch:x", "harness_handoff", None, InboxKind.HARNESS_HANDOFF),
    (11, "system", "quota-warning:x", "quota_warning", None, InboxKind.RETIRED),
    # An updated peer's row, accepted before this host was updated.
    (12, _PEER, "e", "peer", None, InboxKind.PEER),
)


def _previous_database(
    tmp_path: Path, downgrade: Callable[[Path], None] = downgrade_to_version_6
) -> Path:
    database = tmp_path / "agent.db"
    AGENT_DB.ensure(database, darwin=False, timeout_s=2)
    downgrade(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        _ = conn.execute("INSERT INTO host_authority VALUES (1, 'c', ?)", (str(_AGENT),))
        for ident, principal, key, kind, payload, _expected in _ROWS:
            operation = f"operation-{ident}"
            _ = conn.execute(
                "INSERT INTO host_inbox VALUES (?, ?, ?, ?, 'text', ?, 'steer')",
                (ident, operation, principal, kind, payload),
            )
            _ = conn.execute(
                "INSERT INTO host_inbox_receipts VALUES (?, ?, 'old', ?, ?)",
                (principal, key, ident, operation),
            )
        # An id that no row holds any more must not be given out again.
        _ = conn.execute("UPDATE sqlite_sequence SET seq = 20 WHERE name = 'host_inbox'")
        _ = conn.execute("INSERT INTO host_client_inbox_ack (inbox_id) VALUES (1)")
        _ = conn.execute("INSERT INTO host_client_inbox_ack VALUES (3, ?, 1, 'op')", ("a" * 32,))
        _ = conn.execute("INSERT INTO host_client_admission VALUES (3, 'codex', 'native')")
    return database


@pytest.mark.parametrize("downgrade", [downgrade_to_version_5, downgrade_to_version_6])
def test_stored_rows_keep_their_meaning_identity_and_acknowledgements(
    tmp_path: Path, downgrade: Callable[[Path], None]
) -> None:
    database = _previous_database(tmp_path, downgrade)

    assert AGENT_DB.migrate_existing(database, darwin=False, timeout_s=2)

    with AGENT_DB.write(database, darwin=False, timeout_s=2) as conn:
        facts = read_inbound_facts(conn, _AGENT, after_id=0, limit=100)
        assert [(f.receipt.inbox_id, f.kind) for f in facts] == [(row[0], row[5]) for row in _ROWS]
        # A retried operation finds its row and matches it.
        for ident, principal, key, _old, payload, kind in _ROWS:
            receipt = read_receipt(conn, _AGENT, OriginPrincipal(principal), OperationKey(key))
            assert receipt is not None and receipt.inbox_id == ident
            if kind is InboxKind.RETIRED:
                continue
            retried = InboundRequest(
                _AGENT,
                OriginPrincipal(principal),
                OperationKey(key),
                kind,
                "text",
                None if kind is InboxKind.QUESTION_ANSWER else payload,
            )
            assert receipt.digest == request_digest(retried)
        assert conn.execute(
            "SELECT inbox_id, provider, native_key FROM host_client_inbox_ack ORDER BY inbox_id"
        ).fetchall() == [(1, None, None), (3, "codex", "native")]
        assert conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'host_inbox'"
        ).fetchone() == (20,)


def test_a_row_without_its_receipt_stops_the_migration_untouched(tmp_path: Path) -> None:
    database = _previous_database(tmp_path)
    with closing(sqlite3.connect(database)) as conn, conn:
        _ = conn.execute("DELETE FROM host_inbox_receipts WHERE inbox_id = 2")

    with pytest.raises(ValueError, match=r"repair agent\.db by hand"):
        _ = AGENT_DB.migrate_existing(database, darwin=False, timeout_s=2)

    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (6,)
        assert conn.execute("SELECT count(*) FROM host_inbox").fetchone() == (len(_ROWS),)
