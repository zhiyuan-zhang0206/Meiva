import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.history.transcript_timeline.sent import (
    ArchivedInputError,
    archived_sent_loader,
)
from base.lm.harness.session.transcript.entries import InputRow

_AT = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)
_AGENT = 7


def _inbound_fact(
    conn: sqlite3.Connection,
    *,
    row_id: int,
    agent_id: int = _AGENT,
    claimed: bool = True,
    digest_valid: bool = True,
) -> None:
    raw = json.dumps(
        {
            "id": row_id,
            "agent_id": agent_id,
            "kind": "chat",
            "source": "test",
            "content": "Archived input",
            "payload": None,
            "created_at": _AT.isoformat(),
            "claimed_at": _AT.isoformat() if claimed else None,
        }
    )
    envelope = b'{"table":"inbound_messages","row":' + raw.encode() + b"}"
    digest = sha256(envelope).hexdigest() if digest_valid else "0" * 64
    _ = conn.execute(
        "INSERT INTO legacy_offline_facts VALUES ('inbound_messages', ?, ?, ?)",
        (f"[{row_id}]", digest, raw),
    )


def test_archive_resolves_only_exact_claimed_wire_ids_for_the_binding_agent() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        _ = conn.execute(
            "CREATE TABLE legacy_offline_facts "
            "(source_table TEXT, source_key TEXT, source_sha256 TEXT, source_json TEXT)"
        )
        _inbound_fact(conn, row_id=10)
        _inbound_fact(conn, row_id=11, claimed=False)
        _inbound_fact(conn, row_id=12, agent_id=_AGENT + 1)
        resolver = archived_sent_loader(conn, agent_id=_AGENT, epoch=3, harness="claude_code")
        sent = resolver(
            _AT, {wire_id("claude_code", f"inbound-{row}"): InputRow(_AT) for row in (10, 11, 12)}
        )
        assert list(sent) == ["inbound-10"]
        assert [item.payload for item in sent["inbound-10"]] == ["Archived input"]
        agy = archived_sent_loader(conn, agent_id=_AGENT, epoch=3, harness="antigravity")
        assert not agy(_AT, {wire_id("claude_code", "inbound-10"): InputRow(_AT)})


def test_archive_rejects_broken_evidence_and_is_optional_for_local_birth() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        wanted = {wire_id("codex", "inbound-10"): InputRow(_AT)}
        empty = archived_sent_loader(conn, agent_id=_AGENT, epoch=3, harness="codex")
        assert not empty(_AT, wanted)
        _ = conn.execute(
            "CREATE TABLE legacy_offline_facts "
            "(source_table TEXT, source_key TEXT, source_sha256 TEXT, source_json TEXT)"
        )
        _inbound_fact(conn, row_id=10, digest_valid=False)
        resolver = archived_sent_loader(conn, agent_id=_AGENT, epoch=3, harness="codex")
        with pytest.raises(ArchivedInputError):
            _ = resolver(_AT, wanted)
