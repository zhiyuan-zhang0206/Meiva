import json
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import TypedDict
from uuid import UUID

import httpx
import pytest
import zstandard
from pydantic import TypeAdapter

from base.agents.history.runtime_locators import RecordBodyLocator, RecordHarness, anchor_digest
from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.agents.runtime_events.model import wire_key
from base.agents.runtime_events.provider_binding import (
    RecordBindingRange,
    ensure_binding_schema,
    import_record_bindings,
    staged_record_binding_batches,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import body_digest
from base.db.sqlite.write import read_transaction, write_transaction
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    OWNER_TOKEN,
    configure_node,
    get_when,
    seed_old_publications,
    serve_fixture,
    start_gateway,
    start_owner,
)

_AGENT_ROUTE = f"/api/node/agents/{AGENT}"
_RECEIPT = TypeAdapter(dict[str, object])
_PUBLICATION_FACTS = TypeAdapter(list[tuple[str, str]])
_OLD_REPLY = "A verified provider reply"
_OLD_REPLY_ID = 9_007_199_254_740_993
_OLD_SESSION = "2a38010f-0000-4000-8000-000000000001"
_OLD_BINDING = UUID("0198c1a0-0000-7000-8000-000000000001")


class _ImportedEntry(TypedDict):
    publication_id: str
    content: str | None
    reply_unavailable: bool


class _ImportedPage(TypedDict):
    entries: list[_ImportedEntry]
    next_after_id: str | None


_IMPORTED_PAGE = TypeAdapter(_ImportedPage)


def _frozen_fact(conn: Connection, table: str, key: list[int], row: dict[str, object]) -> str:
    content = json.dumps(row, separators=(",", ":"))
    digest = body_digest(b'{"table":"' + table.encode() + b'","row":' + content.encode() + b"}")
    _ = conn.execute(
        "INSERT INTO legacy_offline_facts VALUES (?, ?, ?, ?)",
        (table, json.dumps(key, separators=(",", ":")), digest, content),
    )
    return digest


def _record_fixture(home: Path, harness: RecordHarness) -> tuple[Path, bytes, RecordBodyLocator]:
    stamp = "2026-09-01T00:00:00.000Z"
    text = f"{DISPLAY_TO_USER}\n{_OLD_REPLY}"
    prefix = b""
    match harness:
        case "claude_code":
            path = home / f"{_OLD_SESSION}.jsonl"
            row = {
                "uuid": "reply-row",
                "type": "assistant",
                "sessionId": _OLD_SESSION,
                "timestamp": stamp,
                "message": {
                    "id": "reply-message",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": text}],
                },
            }
        case "codex":
            path = home / f"rollout-fixture-{_OLD_SESSION}.jsonl.zst"
            prefix = (
                json.dumps({"type": "session_meta", "payload": {"id": _OLD_SESSION}}).encode()
                + b"\n"
            )
            row = {
                "type": "event_msg",
                "timestamp": stamp,
                "payload": {
                    "type": "item_completed",
                    "thread_id": _OLD_SESSION,
                    "turn_id": "old-turn",
                    "started_at_ms": 1797062400000,
                    "completed_at_ms": 1797062400001,
                    "item": {
                        "type": "AgentMessage",
                        "id": "old-message",
                        "phase": "final_answer",
                        "content": [{"type": "Text", "text": text}],
                    },
                },
            }
        case "antigravity":
            path = home / _OLD_SESSION / ".system_generated" / "logs" / "transcript_full.jsonl"
            path.parent.mkdir(parents=True)
            row = {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": stamp,
                "content": text,
                "step_index": 1,
            }
    native = prefix + json.dumps(row).encode() + b"\n"
    _ = path.write_bytes(zstandard.compress(native) if path.suffix == ".zst" else native)
    return (
        path,
        native,
        RecordBodyLocator(
            seq="3",
            source_key=wire_key(b"A" * 32),
            start=len(prefix),
            end=len(native),
            block=0,
            anchor=anchor_digest(row),
        ),
    )


def _seed_reference_manifest(
    home: Path, database: Path, receipt: bytes, harness: RecordHarness, *, revision: int = 4
) -> tuple[Path, Path]:
    record, native, locator = _record_fixture(home, harness)
    anchor = "00" * 32
    scope = RecordBindingRange(
        wire_version=1,
        agent_id=28,
        epoch=2,
        harness=harness,
        session_id=_OLD_SESSION,
        binding_id=_OLD_BINDING,
        binding_revision=3,
        placement_revision=revision,
        record_revision="fixture-origin",
        floor=0,
        sealed_end=len(native),
        seal_anchor=extend_jsonl_anchor(anchor, native),
        start_anchor=anchor,
    )
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        ensure_binding_schema(conn)
        _ = import_record_bindings(
            conn, scope, staged_record_binding_batches(record, scope, (locator,))
        )
        placement_hash = _frozen_fact(
            conn, "agents_meta", [28], {"id": 28, "machine": "mini", "transfer_revision": 4}
        )
        event_hash = _frozen_fact(
            conn,
            "agent_runtime_events",
            [28, 3],
            {
                "agent_id": 28,
                "seq": 3,
                "epoch": 2,
                "kind": "reply",
                "visible": True,
                "provenance": "provider",
                "record_body_unavailable": False,
                "source_key": f"\\x{(b'A' * 32).hex()}",
                "binding_id": str(_OLD_BINDING),
                "start_pos": locator.start,
                "end_pos": locator.end,
                "block_pos": locator.block,
                "anchor_digest": f"\\x{locator.anchor}",
            },
        )
    path = database.with_name("migration-references.json")
    _ = path.write_text(
        json.dumps(
            {
                "version": 1,
                "agent_uuid": str(AGENT),
                "migration_receipt_sha256": sha256(receipt).hexdigest(),
                "placement_fact_sha256": placement_hash,
                "records": {str(_OLD_BINDING): str(record)},
                "entries": [
                    {
                        "publication_id": _OLD_REPLY_ID,
                        "event_seq": 3,
                        "event_sha256": event_hash,
                        "binding_id": str(_OLD_BINDING),
                    }
                ],
            },
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path, record


@pytest.mark.parametrize(
    ("harness", "revision"),
    [("claude_code", 4), ("codex", 4), ("antigravity", 4), ("claude_code", 3)],
)
async def test_import_history_resolves_only_frozen_locally_owned_provider_records(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    harness: RecordHarness,
    revision: int,
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    database, receipt = seed_old_publications(home)
    proof, record = _seed_reference_manifest(
        home, database, receipt.read_bytes(), harness, revision=revision
    )
    config = configure_node(
        home,
        owner_port,
        history_receipt=sha256(receipt.read_bytes()).hexdigest(),
        reference_receipt=sha256(proof.read_bytes()).hexdigest(),
    )
    before = sha256(database.read_bytes()).hexdigest()
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
        ) as web,
    ):
        history = f"{_AGENT_ROUTE}/history"
        first = await get_when(web, f"{history}?limit=1", lambda reply: reply.status_code == 200)
        assert _IMPORTED_PAGE.validate_json(first.content)["next_after_id"] == "12000"
        page = await web.get(history, params={"after_id": "12000"})
        [row] = _IMPORTED_PAGE.validate_json(page.content)["entries"]
        assert row["publication_id"] == str(_OLD_REPLY_ID)
        expected = _OLD_REPLY if revision == 4 else None
        assert row["content"] == expected
        assert row["reply_unavailable"] is (expected is None)
        _ = record.write_bytes(b'{"different":"provider record"}\n')
        missing = await web.get(history, params={"after_id": "12000"})
        assert (
            _IMPORTED_PAGE.validate_json(missing.content)["entries"][0]["reply_unavailable"] is True
        )
        tail = await web.get(history, params={"after_id": str(_OLD_REPLY_ID)})
        assert _IMPORTED_PAGE.validate_json(tail.content) == {"entries": [], "next_after_id": None}
        _ = proof.write_bytes(proof.read_bytes() + b" ")
        stale = await web.get(history)
        inline, reference = _IMPORTED_PAGE.validate_json(stale.content)["entries"]
        assert inline["content"] == "A published answer"
        assert reference["content"] is None
    assert sha256(database.read_bytes()).hexdigest() == before


async def test_node_import_history_requires_proof_and_local_ownership(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    database, receipt = seed_old_publications(home)
    proof = receipt.read_bytes()
    before = sha256(database.read_bytes()).digest()
    config = configure_node(home, owner_port, history_receipt=sha256(proof).hexdigest())
    history = f"{_AGENT_ROUTE}/history"
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = await get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
        assert _RECEIPT.validate_json(roster.content) == {
            "agents": [],
            "archived_agents": [str(AGENT)],
        }
        await _assert_imported_history_pages(web, history)
        assert (
            await web.get(history, headers={"Authorization": f"Bearer {OWNER_TOKEN}"})
        ).status_code == 401
        assert (await web.get(f"/api/node/agents/{OTHER_AGENT}/history")).status_code == 404
        assert (await web.get(f"{_AGENT_ROUTE}/timeline")).status_code == 404
        _ = receipt.write_bytes(proof + b" ")
        assert (await web.get(history)).status_code == 503

        _ = receipt.write_bytes(proof)
        assert sha256(database.read_bytes()).digest() == before
        assert not (home / "claude-config" / "launches").exists()

        saved = database.rename(database.with_suffix(".saved"))
        try:
            roster = await web.get("/api/node/agents")
            assert roster.status_code == 200
            assert _RECEIPT.validate_json(roster.content) == {"agents": []}
            assert not database.exists()
        finally:
            _ = saved.rename(database)

        origin = signed_origin()
        authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
        with write_transaction(database, darwin=False, timeout_s=3) as conn:
            authority.observe(
                conn,
                trust=verify_document(signed_membership()),
                chain=[origin, signed_handoff(origin, "air")],
            )
        assert (await web.get(history)).status_code == 503
        roster = await web.get("/api/node/agents")
        assert roster.status_code == 200
        assert _RECEIPT.validate_json(roster.content) == {"agents": []}


async def _assert_imported_history_pages(web: httpx.AsyncClient, history: str) -> None:
    first = await web.get(history, params={"limit": 1})
    assert first.status_code == 200 and first.headers["Cache-Control"] == "no-store"
    assert _RECEIPT.validate_json(first.content) == {
        "entries": [
            {
                "publication_id": "12000",
                "created_at": "2026-09-01T00:00:00+00:00",
                "content": "A published answer",
                "reply_unavailable": False,
                "seen": True,
            }
        ],
        "next_after_id": "12000",
    }
    second = await web.get(history, params={"after_id": "12000"})
    assert second.status_code == 200
    assert _RECEIPT.validate_json(second.content) == {
        "entries": [
            {
                "publication_id": "9007199254740993",
                "created_at": "2026-09-01T00:00:00+00:00",
                "content": None,
                "reply_unavailable": True,
                "seen": False,
            }
        ],
        "next_after_id": None,
    }


def _blocked_proof(database: Path, receipt: Path, *, case: str) -> tuple[str, Path]:
    original = _RECEIPT.validate_json(receipt.read_bytes())
    original.update(
        status="inactive_blocked",
        read_only_archive=case == "archived_source",
        blockers=[
            "blocked:legacy_inbound_retry_keys_need_cutover_fence",
            "blocked:legacy_agent_not_drained",
        ],
    )
    raw = json.dumps(original).encode()
    _ = receipt.write_bytes(raw)
    digest = sha256(raw).hexdigest()
    with read_transaction(database, timeout_s=3) as conn:
        facts = _PUBLICATION_FACTS.validate_python(
            conn.execute("""
            SELECT CAST(json_extract(source_key, '$[0]') AS TEXT), source_sha256
            FROM legacy_offline_facts WHERE source_table='agent_publications'
            """).fetchall()
        )
    approval = {
        key: original[key]
        for key in ("version", "agent_uuid", "alias", "owner", "scope_sha256", "origin_sha256")
    }
    approval["migration_receipt_sha256"] = digest
    approval["publication_facts"] = dict(facts[1:] if case == "missing_row" else facts)
    path = receipt.with_name("blocked-history-receipt.json")
    _ = path.write_text(json.dumps(approval))
    path.chmod(0o600)
    return digest, path


@pytest.mark.parametrize(
    "case", ["verified", "wrong_alias", "missing_row", "archived_source", "active_placement"]
)
async def test_blocked_import_has_independent_read_only_history(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], case: str
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    database, receipt = seed_old_publications(home)
    original_digest, proof = _blocked_proof(database, receipt, case=case)
    references, record = _seed_reference_manifest(
        home, database, receipt.read_bytes(), "claude_code"
    )
    if case == "active_placement":
        authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
        with write_transaction(database, darwin=False, timeout_s=3) as conn:
            authority.activate(
                conn, trust=verify_document(signed_membership()), chain=[signed_origin()]
            )
    config = configure_node(
        home,
        owner_port,
        history_receipt=original_digest,
        reference_receipt=sha256(references.read_bytes()).hexdigest(),
        blocked_history_receipt=sha256(proof.read_bytes()).hexdigest(),
        blocked_history_alias=42 if case == "wrong_alias" else 28,
    )
    before = sha256(database.read_bytes()).digest()
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
        ) as web,
    ):
        await _assert_blocked_execution(web)
        route = f"{_AGENT_ROUTE}/history"
        response = await web.get(route)
        if case == "verified":
            await _assert_blocked_publications(web, response, route, proof, record)
        else:
            assert response.status_code == 503
    assert sha256(database.read_bytes()).digest() == before
    assert sha256(receipt.read_bytes()).hexdigest() == original_digest
    assert not (home / "claude-config" / "launches").exists()


async def _assert_blocked_execution(web: httpx.AsyncClient) -> None:
    roster = await get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
    assert _RECEIPT.validate_json(roster.content) == {
        "agents": [],
        "archived_agents": [str(AGENT)],
    }
    assert (
        await web.post(
            f"{_AGENT_ROUTE}/inbox",
            json={
                "operation_key": "blocked-fixture",
                "content": "Fixture must stay inactive",
            },
        )
    ).status_code == 404
    assert (await web.get(f"{_AGENT_ROUTE}/timeline")).status_code == 404
    route = f"{_AGENT_ROUTE}/history"
    assert (
        await web.get(route, headers={"Authorization": f"Bearer {OWNER_TOKEN}"})
    ).status_code == 401


async def _assert_blocked_publications(
    web: httpx.AsyncClient, response: httpx.Response, route: str, proof: Path, record: Path
) -> None:
    assert response.status_code == 200
    rows = _IMPORTED_PAGE.validate_json(response.content)["entries"]
    assert [item["content"] for item in rows] == ["A published answer", _OLD_REPLY]
    _ = record.write_bytes(b'{"synthetic":"provider file changed"}\n')
    withheld = _IMPORTED_PAGE.validate_json((await web.get(route)).content)["entries"]
    assert withheld[0]["content"] == "A published answer"
    assert withheld[1]["content"] is None and withheld[1]["reply_unavailable"]
    _ = proof.write_bytes(proof.read_bytes() + b" ")
    assert (await web.get(route)).status_code == 503
