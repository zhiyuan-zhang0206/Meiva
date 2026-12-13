import asyncio
import json
import os
import shlex
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from sqlite3 import Connection
from typing import BinaryIO, TypedDict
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
from base.agents.to_user.delivery.read_state import import_seen_position
from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    ensure_publication_schema,
    import_publications,
    latest_publication_id,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import body_digest
from base.db.sqlite.write import write_transaction
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor

_AGENT_ROUTE = f"/api/node/agents/{AGENT}"

_OWNER_TOKEN = "owner-fixture-token-owner-fixture-token"  # noqa: S105
_GATEWAY_TOKEN = "gateway-fixture-token-gateway-fixture-token"  # noqa: S105
_RECEIPT = TypeAdapter(dict[str, object])
_OLD_REPLY = "A verified provider reply"
_OLD_REPLY_ID = 9_007_199_254_740_993
_OLD_SESSION = "2a38010f-0000-4000-8000-000000000001"
_OLD_BINDING = UUID("0198c1a0-0000-7000-8000-000000000001")


class _Result(TypedDict):
    session_id: str
    provider_turn_id: str


class _Entry(TypedDict):
    inbox_id: int
    input: str
    status: str
    result: _Result | None
    reply: str | None


class _Page(TypedDict):
    entries: list[_Entry]
    next_after_id: int | None


_PAGE = TypeAdapter(_Page)


class _ImportedEntry(TypedDict):
    publication_id: str
    content: str | None
    reply_unavailable: bool


class _ImportedPage(TypedDict):
    entries: list[_ImportedEntry]
    next_after_id: str | None


_IMPORTED_PAGE = TypeAdapter(_ImportedPage)


def _claude_executable(home: Path) -> Path:
    fixture = home / "claude_fixture.py"
    source = files("services.agent_runner.agent_host.invocation.provider.tests").joinpath(
        "owner_claude_cli.py"
    )
    _ = fixture.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    executable = home / "claude"
    _ = executable.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fixture))} "$@"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return executable


def _configure(
    home: Path,
    port: int,
    *,
    history_receipt: str | None = None,
    reference_receipt: str | None = None,
) -> Path:
    workspace = home / "workspace"
    provider_home = home / "claude-config"
    for directory in (workspace, provider_home):
        directory.mkdir()
    for name, token in (("owner-token", _OWNER_TOKEN), ("gateway-token", _GATEWAY_TOKEN)):
        file = home / name
        _ = file.write_text(token, encoding="ascii")
        file.chmod(0o600)
    membership = signed_membership()
    placement = signed_origin()
    config = home / "owner.json"
    _ = config.write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": CLUSTER,
                "operator_key": public_key(KEYS["operator"]).hex(),
                "genesis_digest": verify_document(membership).revision.digest,
                "membership": [
                    {
                        "payload": membership.signing_bytes().decode(),
                        "signature": membership.signature.hex(),
                    }
                ],
                "agents": [
                    {
                        "agent": str(AGENT),
                        "placement": [
                            {
                                "payload": placement.signing_bytes().decode(),
                                "signature": placement.signature.hex(),
                            }
                        ],
                        "workspace": str(workspace),
                        "activate": history_receipt is None,
                        "migration_receipt_sha256": history_receipt,
                        "migration_references_sha256": reference_receipt,
                    }
                ],
                "claude": str(_claude_executable(home)),
                "claude_config_dir": str(provider_home),
                "local_token_file": str(home / "owner-token"),
                "port": port,
                "poll_s": 0.05,
                "turn_timeout_s": 10.0,
            }
        ),
        encoding="utf-8",
    )
    return config


async def _start_gateway(
    home: Path, port: int, owner_port: int, env: dict[str, str], log: BinaryIO
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "gateway.http.node",
        "--home",
        str(home),
        "--port",
        str(port),
        "--owner-url",
        f"http://127.0.0.1:{owner_port}",
        "--owner-token-file",
        "owner-token",
        "--token-file",
        "gateway-token",
        env=env,
        stdout=log,
        stderr=asyncio.subprocess.STDOUT,
    )


async def _start_owner(
    home: Path, config: Path, env: dict[str, str], log: BinaryIO
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "services.agent_runner.agent_host.invocation.owner_runtime",
        "--home",
        str(home),
        "--config",
        str(config),
        env=env,
        stdout=log,
        stderr=asyncio.subprocess.STDOUT,
    )


@asynccontextmanager
async def _serve(
    home: Path,
    log_name: str,
    start: Callable[[dict[str, str], BinaryIO], Awaitable[asyncio.subprocess.Process]],
) -> AsyncGenerator[asyncio.subprocess.Process]:
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "MEIVA_HOME": str(home),
        "MEIVA_DB_URL": "postgresql://unused@127.0.0.1:1/unused",
        "MEIVA_REDIS_URL": "redis://127.0.0.1:1/0",
        "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
    }
    log_path = home / log_name
    with log_path.open("ab") as log:
        process = await start(env, log)
        try:
            yield process
        except BaseException as exc:
            exc.add_note(log_path.read_text(encoding="utf-8", errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()


async def _get_when(
    client: httpx.AsyncClient, path: str, ready: Callable[[httpx.Response], bool]
) -> httpx.Response:
    async with asyncio.timeout(15):
        while True:
            with suppress(httpx.ConnectError):
                response = await client.get(path)
                if ready(response):
                    return response
            await asyncio.sleep(0.05)


async def _submit(client: httpx.AsyncClient, key: str, content: str) -> dict[str, object]:
    reply = await client.post(
        f"{_AGENT_ROUTE}/inbox", json={"operation_key": key, "content": content}
    )
    assert reply.status_code == 200, reply.text
    return _RECEIPT.validate_json(reply.content)


async def _completed(client: httpx.AsyncClient, inbox_id: object, expected_reply: str) -> _Entry:
    def ready(response: httpx.Response) -> bool:
        assert response.status_code == 200, response.text
        page = _PAGE.validate_json(response.content)
        return any(
            entry["inbox_id"] == inbox_id and entry["status"] not in {"received", "running"}
            for entry in page["entries"]
        )

    response = await _get_when(client, f"{_AGENT_ROUTE}/timeline", ready)
    page = _PAGE.validate_json(response.content)
    entry = next(entry for entry in page["entries"] if entry["inbox_id"] == inbox_id)
    assert entry["status"] == "completed", entry
    assert entry["reply"] == expected_reply
    return entry


async def _replay_and_continue(
    web: httpx.AsyncClient, first: dict[str, object], first_turn: _Entry
) -> _Entry:
    assert await _submit(web, "first-local", "first message") == {
        **first,
        "inserted": False,
    }
    assert await _completed(web, first["inbox_id"], "reply 1: first message") == first_turn
    second = await _submit(web, "second-local", "continued message")
    assert second["inserted"] is True
    second_turn = await _completed(web, second["inbox_id"], "reply 2: continued message")
    assert second_turn["input"] == "continued message"
    assert await _submit(web, "second-local", "continued message") == {
        **second,
        "inserted": False,
    }
    changed = await web.post(
        f"{_AGENT_ROUTE}/inbox",
        json={"operation_key": "second-local", "content": "different"},
    )
    assert changed.status_code == 409
    page = await web.get(f"{_AGENT_ROUTE}/timeline", params={"limit": 1})
    assert _PAGE.validate_json(page.content) == {
        "entries": [first_turn],
        "next_after_id": first_turn["inbox_id"],
    }
    tail = await web.get(
        f"{_AGENT_ROUTE}/timeline", params={"limit": 1, "after_id": first_turn["inbox_id"]}
    )
    assert _PAGE.validate_json(tail.content) == {
        "entries": [second_turn],
        "next_after_id": None,
    }
    return second_turn


async def test_node_gateway_cold_boot_resume_and_replay(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = _configure(home, owner_port)
    owner = partial(_start_owner, home, config)
    async with (
        _serve(home, "gateway.log", partial(_start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {_GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/node/agents"
        _ = await _get_when(web, roster_path, lambda response: response.status_code == 503)
        denied = await web.get(roster_path, headers={"Authorization": f"Bearer {_OWNER_TOKEN}"})
        assert denied.status_code == 401

        async with _serve(home, "owner.log", owner) as first_owner:
            roster = await _get_when(web, roster_path, lambda response: response.status_code == 200)
            assert _RECEIPT.validate_json(roster.content) == {
                "agents": [
                    {"agent": str(AGENT), "generation": 0, "harness": "claude_code", "node": "mini"}
                ]
            }
            first = await _submit(web, "first-local", "first message")
            assert first["inserted"] is True
            first_turn = await _completed(web, first["inbox_id"], "reply 1: first message")
            assert first_turn["input"] == "first message"
            first_owner.kill()
            assert await first_owner.wait() != 0

        unavailable = await web.get(roster_path)
        assert unavailable.status_code == 503
        async with _serve(home, "owner.log", owner):
            _ = await _get_when(web, roster_path, lambda response: response.status_code == 200)
            second_turn = await _replay_and_continue(web, first, first_turn)

    first_result, second_result = first_turn["result"], second_turn["result"]
    assert first_result is not None and second_result is not None
    session = first_result["session_id"]
    assert session == second_result["session_id"]
    assert first_result["provider_turn_id"] != second_result["provider_turn_id"]
    launches = (home / "claude-config" / "launches").read_text(encoding="utf-8").splitlines()
    assert [line.split()[:2] for line in launches] == [["new", session], ["resume", session]]
    assert (home / "state" / "agents" / str(AGENT) / "agent.db").is_file()


async def test_node_gateway_works_with_peer_interface_absent(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = _configure(home, owner_port)
    node = _RECEIPT.validate_json(config.read_bytes())
    key_path = home / "peer-key"
    _ = key_path.write_text(KEYS["mini"].private_bytes_raw().hex(), encoding="ascii")
    key_path.chmod(0o600)
    node["peer"] = {
        "host": "192.0.2.23",
        "protected_peer_network": "192.0.2.0/24",
        "port": peer_port,
        "node_key_file": str(key_path),
        "endpoints": {},
    }
    _ = config.write_text(json.dumps(node), encoding="utf-8")
    async with (
        _serve(home, "owner.log", partial(_start_owner, home, config)),
        _serve(home, "gateway.log", partial(_start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {_GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await _get_when(web, "/api/node/agents", lambda response: response.status_code == 200)
        accepted = await _submit(web, "local-without-peer", "local without peer")
        _ = await _completed(web, accepted["inbox_id"], "reply 1: local without peer")

    assert "Peer listener is waiting for its configured interface" in (
        home / "owner.log"
    ).read_text(encoding="utf-8")


def _seed_old_publications(home: Path) -> tuple[Path, Path]:
    directory = home / "state" / "agents" / str(AGENT)
    directory.mkdir(parents=True)
    database = directory / "agent.db"
    origin = signed_origin()
    authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    scope = sha256(b"fixture frozen import").hexdigest()
    created = datetime(2026, 9, 1, tzinfo=UTC)
    publications = [
        StoredPublication(12000, "inline", "sdk", created, content="A published answer"),
        StoredPublication(9007199254740993, "ref", "prefix", created, runtime_source_key=b"A" * 32),
    ]
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        authority.create_schema(conn)
        authority.observe(conn, trust=verify_document(signed_membership()), chain=[origin])
        ensure_publication_schema(conn)
        _ = import_publications(conn, publications)
        import_seen_position(conn, seen_id=12000, latest_delivery_id=latest_publication_id)
        _ = conn.execute("CREATE TABLE legacy_offline_scope (scope TEXT) STRICT")
        _ = conn.execute("INSERT INTO legacy_offline_scope VALUES (?)", (scope,))
        _ = conn.execute("""
            CREATE TABLE legacy_offline_facts (
                source_table TEXT, source_key TEXT, source_sha256 TEXT, source_json TEXT
            ) STRICT
            """)
        for publication in publications:
            ref = publication.runtime_source_key
            source = json.dumps(
                {
                    "id": publication.id,
                    "agent_id": 28,
                    "created_at": created.isoformat(),
                    "source_key": publication.source_key,
                    "mode": publication.mode,
                    "content": publication.content,
                    "runtime_source_key": None if ref is None else f"\\x{ref.hex()}",
                }
            )
            source_digest = body_digest(
                b'{"table":"agent_publications","row":' + source.encode() + b"}"
            )
            _ = conn.execute(
                "INSERT INTO legacy_offline_facts VALUES ('agent_publications', ?, ?, ?)",
                (json.dumps([publication.id]), source_digest, source),
            )
    receipt = directory / "migration-receipt.json"
    _ = receipt.write_text(
        json.dumps(
            {
                "version": 1,
                "agent_uuid": str(AGENT),
                "alias": 28,
                "owner": "mini",
                "status": "inactive_reconciled",
                "scope_sha256": scope,
                "origin_sha256": body_digest(origin.signing_bytes() + origin.signature),
                "source_counts": {"agent_publications": 2},
            }
        )
    )
    receipt.chmod(0o600)
    return database, receipt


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
    database, receipt = _seed_old_publications(home)
    proof, record = _seed_reference_manifest(
        home, database, receipt.read_bytes(), harness, revision=revision
    )
    config = _configure(
        home,
        owner_port,
        history_receipt=sha256(receipt.read_bytes()).hexdigest(),
        reference_receipt=sha256(proof.read_bytes()).hexdigest(),
    )
    before = sha256(database.read_bytes()).hexdigest()
    async with (
        _serve(home, "owner.log", partial(_start_owner, home, config)),
        _serve(home, "gateway.log", partial(_start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {_GATEWAY_TOKEN}"},
            trust_env=False,
        ) as web,
    ):
        history = f"{_AGENT_ROUTE}/history"
        first = await _get_when(web, f"{history}?limit=1", lambda reply: reply.status_code == 200)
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
    database, receipt = _seed_old_publications(home)
    proof = receipt.read_bytes()
    before = sha256(database.read_bytes()).digest()
    config = _configure(home, owner_port, history_receipt=sha256(proof).hexdigest())
    history = f"{_AGENT_ROUTE}/history"
    async with (
        _serve(home, "owner.log", partial(_start_owner, home, config)),
        _serve(home, "gateway.log", partial(_start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {_GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = await _get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
        assert _RECEIPT.validate_json(roster.content) == {
            "agents": [],
            "archived_agents": [str(AGENT)],
        }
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
        assert (
            await web.get(history, headers={"Authorization": f"Bearer {_OWNER_TOKEN}"})
        ).status_code == 401
        assert (await web.get(f"/api/node/agents/{OTHER_AGENT}/history")).status_code == 404
        assert (await web.get(f"{_AGENT_ROUTE}/timeline")).status_code == 404
        _ = receipt.write_bytes(proof + b" ")
        assert (await web.get(history)).status_code == 503
        _ = receipt.write_bytes(proof)
        assert sha256(database.read_bytes()).digest() == before
        assert not (home / "claude-config" / "launches").exists()

        origin = signed_origin()
        authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
        with write_transaction(database, darwin=False, timeout_s=3) as conn:
            authority.observe(
                conn,
                trust=verify_document(signed_membership()),
                chain=[origin, signed_handoff(origin, "air")],
            )
        assert (await web.get(history)).status_code == 503
