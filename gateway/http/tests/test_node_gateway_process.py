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
from tempfile import TemporaryDirectory
from typing import BinaryIO, NotRequired, TypedDict

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError
from base.agents.to_user.delivery.read_state import import_seen_position
from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    ensure_publication_schema,
    import_publications,
    latest_publication_id,
)
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_link,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, body_digest
from base.db.sqlite.write import read_transaction, write_transaction

_AGENT_ROUTE = f"/api/node/agents/{AGENT}"

_OWNER_TOKEN = "owner-fixture-token-owner-fixture-token"  # noqa: S105
_GATEWAY_TOKEN = "gateway-fixture-token-gateway-fixture-token"  # noqa: S105
_RECEIPT = TypeAdapter(dict[str, object])


class _Result(TypedDict):
    session_id: str
    provider_turn_id: str


class _Entry(TypedDict):
    inbox_id: int
    cancel_requested: NotRequired[bool]
    input: str
    status: str
    result: _Result | None
    reply: str | None


class _Page(TypedDict):
    entries: list[_Entry]
    next_after_id: int | None


_PAGE = TypeAdapter(_Page)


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
    home: Path, port: int, *, history_receipt: str | None = None, sdk_peer_port: int | None = None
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
    sdk_scope, sdk_agents = _sdk_config(home, sdk_peer_port)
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
                    },
                    *sdk_agents,
                ],
                **sdk_scope,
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


def _sdk_config(home: Path, port: int | None) -> tuple[dict[str, object], list[dict[str, object]]]:
    if port is None:
        return {}, []
    workspace = home / "sdk-target"
    workspace.mkdir()
    _ = (home / "workspace" / "sdk-fixture.txt").write_text("registered workspace")
    key = home / "sdk-node-key"
    _ = key.write_text(KEYS["mini"].private_bytes_raw().hex())
    key.chmod(0o600)
    proof = signed_link(
        index=0,
        owner="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    peer: dict[str, object] = {
        "host": "127.0.0.1",
        "port": port,
        "node_key_file": str(key),
        "endpoints": {},
    }
    target: dict[str, object] = {
        "agent": str(OTHER_AGENT),
        "placement": [
            {"payload": proof.signing_bytes().decode(), "signature": proof.signature.hex()}
        ],
        "workspace": str(workspace),
        "activate": True,
    }
    return {"enable_sdk": True, "peer": peer}, [target]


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


async def _operator_cli(home: Path, *args: str) -> tuple[int, str, str]:
    executable = Path(sys.executable).with_name("meiva")
    process = await asyncio.create_subprocess_exec(
        str(executable),
        "agents",
        "--node-config",
        str(home / "operator.json"),
        *args,
        env={
            "HOME": str(home),
            "PATH": os.defpath,
            "MEIVA_HOME": str(home / "absent-legacy-home"),
            "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
            "MEIVA_DB_URL": "postgresql://unused@127.0.0.1:1/unused",
            "MEIVA_REDIS_URL": "redis://127.0.0.1:1/0",
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert not (home / "absent-legacy-home").exists()
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()


async def _operator_send(home: Path, agent: str, content: str) -> tuple[int, str, str]:
    return await _operator_cli(
        home, "send", agent, content, "--source", "user", "--client-message-id", "cli-operation"
    )


async def test_operator_cli_alias_uuid_replay_and_gateway_failure(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = _configure(home, owner_port)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    _ = (home / "operator.json").write_text(
        json.dumps(
            {
                "url": gateway_url,
                "token_file": str(home / "gateway-token"),
                "aliases": {"42": str(AGENT)},
            }
        ),
        encoding="utf-8",
    )
    async with (
        _serve(home, "gateway.log", partial(_start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=gateway_url,
            headers={"Authorization": f"Bearer {_GATEWAY_TOKEN}"},
            trust_env=False,
        ) as web,
    ):
        roster_path = "/api/node/agents"
        _ = await _get_when(web, roster_path, lambda response: response.status_code == 503)
        code, out, error = await _operator_cli(home, "ls")
        assert (code, out, error) == (1, "", "meiva agents: Node gateway returned HTTP 503\n")

        async with _serve(home, "owner.log", partial(_start_owner, home, config)):
            _ = await _get_when(web, roster_path, lambda response: response.status_code == 200)
            code, out, error = await _operator_cli(home, "ls", "--query", "42")
            assert (code, error) == (0, "")
            assert out.splitlines()[-1] == f"42\t{AGENT}\tmini\tclaude_code\t0"

            code, out, error = await _operator_send(home, "42", "first CLI message")
            assert (code, error) == (0, "")
            receipt = _RECEIPT.validate_json(out)
            assert receipt["inserted"] is True

            code, out, error = await _operator_send(home, str(AGENT), "first CLI message")
            assert (code, error) == (0, "")
            assert _RECEIPT.validate_json(out) == {**receipt, "inserted": False}

            code, out, error = await _operator_send(home, "42", "changed")
            assert (code, out, error) == (1, "", "meiva agents: Node gateway returned HTTP 409\n")

            first = await _completed(web, receipt["inbox_id"], "reply 1: first CLI message")
            code, out, error = await _operator_cli(home, "timeline", "42", "--limit", "1")
            assert (code, error) == (0, "")
            assert _PAGE.validate_json(out) == {"entries": [first], "next_after_id": None}
            code, out, error = await _operator_cli(
                home, "timeline", str(AGENT), "--after-id", str(first["inbox_id"])
            )
            assert (code, error) == (0, "")
            assert _PAGE.validate_json(out) == {"entries": [], "next_after_id": None}

    code, out, error = await _operator_cli(home, "ls")
    assert (code, out, error) == (1, "", "meiva agents: Node gateway is unreachable\n")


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


async def test_stopping_a_claimed_turn_over_http_survives_cold_boot(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = _configure(home, owner_port)
    owner = partial(_start_owner, home, config)
    provider = home / "claude-config"
    timeline = f"{_AGENT_ROUTE}/timeline"
    roster = "/api/node/agents"
    async with (
        _serve(home, "gateway.log", partial(_start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {_GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        async with _serve(home, "owner.log", owner):
            _ = await _get_when(web, roster, lambda reply: reply.status_code == 200)
            first = await _submit(web, "active-for-cancel", "wait")
            queued = await _submit(web, "queued-after-cancel", "next")
            stop = f"{_AGENT_ROUTE}/turns/{first['inbox_id']}/cancel"
            queued_stop = f"{_AGENT_ROUTE}/turns/{queued['inbox_id']}/cancel"
            _ = await _get_when(
                web,
                timeline,
                lambda reply: (
                    reply.status_code == 200
                    and any(file.stat().st_size for file in provider.glob("projects/*/*.jsonl"))
                ),
            )
            assert (await web.post(queued_stop, json={"generation": 0})).status_code == 404
            assert (await web.post(stop, json={"generation": 1})).status_code == 409
            unauthorized = await web.post(
                stop, json={"generation": 0}, headers={"Authorization": f"Bearer {_OWNER_TOKEN}"}
            )
            assert unauthorized.status_code == 401
            requested = await web.post(stop, json={"generation": 0})
            assert requested.status_code == 200
            assert _RECEIPT.validate_json(requested.content) == {
                "agent": str(AGENT),
                "inbox_id_decimal": str(first["inbox_id"]),
                "generation": 0,
                "status": "running",
                "cancel_requested": True,
            }

            def settled(reply: httpx.Response) -> bool:
                return reply.status_code == 200 and any(
                    item["status"] == "reconciliation_required" and item.get("cancel_requested")
                    for item in _PAGE.validate_json(reply.content)["entries"]
                )

            _ = await _get_when(web, timeline, settled)

        async with _serve(home, "owner.log", owner):
            _ = await _get_when(web, roster, lambda reply: reply.status_code == 200)
            replay = await web.post(stop, json={"generation": 0})
            assert replay.status_code == 200
            result = _RECEIPT.validate_json(replay.content)
            assert (
                result["cancel_requested"] is True and result["status"] == "reconciliation_required"
            )
            page = _PAGE.validate_json((await web.get(timeline)).content)
            assert [row["status"] for row in page["entries"]] == [
                "reconciliation_required",
                "received",
            ]

    assert len((provider / "launches").read_text(encoding="utf-8").splitlines()) == 1


async def test_harness_tool_sdk_uses_the_local_agent_authority(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    with TemporaryDirectory(prefix="mh-sdk.", dir="/tmp") as directory:
        await _probe_harness_sdk(Path(directory).resolve(), unused_tcp_port_factory)


async def _probe_harness_sdk(home: Path, unused_tcp_port_factory: Callable[[], int]) -> None:
    owner_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = _configure(home, owner_port, sdk_peer_port=peer_port)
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
        _ = await _get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
        unmanaged = OwnerSDKClient(home / "run" / "owner-sdk.sock")
        with pytest.raises(OwnerSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(unmanaged.identity)

        first = await _submit(web, "call-node-sdk", f"sdk send to {OTHER_AGENT}")
        _ = await _completed(web, first["inbox_id"], str(AGENT))
        timeline = f"/api/node/agents/{OTHER_AGENT}/timeline"
        _ = await _get_when(
            web,
            timeline,
            lambda reply: (
                reply.status_code == 200
                and any(
                    item["status"] == "completed"
                    for item in _PAGE.validate_json(reply.content)["entries"]
                )
            ),
        )
        database = home / "state" / "agents" / str(OTHER_AGENT) / "agent.db"
        with read_transaction(database, timeout_s=3) as conn:
            assert conn.execute(
                "SELECT principal, operation_key FROM owner_inbox_receipts"
            ).fetchall() == [
                (f"agent:{AGENT}", "fixture-sdk-send"),
            ]
            assert conn.execute("SELECT content FROM owner_inbox").fetchall() == [
                ("hello through SDK",)
            ]
