import asyncio
import json
import os
import random
import shlex
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from hashlib import blake2s, sha256
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import httpx
from pydantic import JsonValue, TypeAdapter

from base.agents.to_user.delivery.read_state import import_seen_position
from base.agents.to_user.delivery.sqlite_store import (
    ensure_publication_schema,
)
from base.agents.to_user.delivery.timeline_row import (
    latest_publication_seq,
    record_publication_timeline_row,
)
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.peer_contract.trust import body_digest
from base.db.sqlite.write import write_transaction
from base.host.env.port_lease import lease_ports

HOST_TOKEN = "fixture-host-token-host-fixture-token"  # noqa: S105
GATEWAY_TOKEN = "fixture-gateway-token-gateway-fixture-token"  # noqa: S105
_RECEIPT = TypeAdapter(dict[str, object])


def lease_fixture_ports(count: int) -> list[int]:
    return lease_ports(count, rng=random.SystemRandom())


def operator_key(label: str) -> str:
    identifier = UUID(bytes=blake2s(label.encode(), digest_size=16).digest(), version=4)
    return f"{NODE_SEND_OPERATION_PREFIX}{identifier}"


def _claude_executable(home: Path) -> Path:
    fixture = home / "claude_fixture.py"
    source = files("services.agent_runner.agent_host.invocation.provider.tests").joinpath(
        "host_claude_cli.py"
    )
    _ = fixture.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    executable = home / "claude"
    _ = executable.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fixture))} "$@"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return executable


def configure_node(
    home: Path,
    port: int,
    *,
    history_receipt: str | None = None,
    reference_receipt: str | None = None,
    blocked_history_receipt: str | None = None,
    blocked_history_alias: int = 28,
    sdk_peer_port: int | None = None,
    legacy_aliases: bool = False,
    birth: bool = False,
) -> Path:
    workspace = home / "workspace"
    provider_home = home / ".claude"
    for directory in (workspace, provider_home):
        directory.mkdir()
    for name, token in (("host-token", HOST_TOKEN), ("gateway-token", GATEWAY_TOKEN)):
        file = home / name
        _ = file.write_text(token, encoding="ascii")
        file.chmod(0o600)
    del birth
    config = home / "host-config.json"
    sdk_scope, sdk_agents = _sdk_config(home, sdk_peer_port)
    if legacy_aliases:
        sdk_scope["legacy_aliases"] = legacy_alias_entries(((42, AGENT), (43, OTHER_AGENT)))
    if blocked_history_receipt is not None:
        sdk_scope["legacy_aliases"] = legacy_alias_entries(((blocked_history_alias, AGENT),))
    _ = config.write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": CLUSTER,
                "agents": [
                    {
                        "agent": str(AGENT),
                        "host_node": "mini",
                        "workspace": str(workspace),
                        "activate": history_receipt is None,
                        "migration_receipt_sha256": history_receipt,
                        "migration_references_sha256": reference_receipt,
                        "blocked_history_receipt_sha256": blocked_history_receipt,
                    },
                    *sdk_agents,
                ],
                **sdk_scope,
                "claude": str(_claude_executable(home)),
                "local_token_file": str(home / "host-token"),
                "port": port,
                "poll_s": 0.05,
            }
        ),
        encoding="utf-8",
    )
    return config


CLUSTER_TOKEN = "fixture-relay-cluster-token-0123456789abcdef"  # noqa: S105


def write_cluster_token(home: Path) -> Path:
    path = home / "cluster-token"
    _ = path.write_text(CLUSTER_TOKEN, encoding="ascii")
    path.chmod(0o600)
    return path


def legacy_alias_entries(entries: tuple[tuple[int, UUID], ...]) -> list[JsonValue]:
    result: list[JsonValue] = []
    for alias, agent in entries:
        result.append({"alias": alias, "agent": str(agent)})
    return result


def _sdk_config(home: Path, port: int | None) -> tuple[dict[str, object], list[dict[str, object]]]:
    if port is None:
        return {}, []
    workspace = home / "sdk-target"
    workspace.mkdir()
    _ = (home / "workspace" / "sdk-fixture.txt").write_text("registered workspace")
    peer: dict[str, object] = {
        "host": "127.0.0.1",
        "port": port,
        "cluster_token_file": str(write_cluster_token(home)),
        "endpoints": {},
    }
    target: dict[str, object] = {
        "agent": str(OTHER_AGENT),
        "host_node": "mini",
        "workspace": str(workspace),
        "activate": True,
    }
    return {"enable_sdk": True, "peer": peer}, [target]


async def start_host(
    home: Path,
    config: Path,
    env: dict[str, str],
    log: BinaryIO,
    *,
    browser_port: int | None = None,
    browser_origin: str | None = None,
) -> asyncio.subprocess.Process:
    browser = (
        ()
        if browser_port is None
        else (
            "--browser-port",
            str(browser_port),
            "--browser-token-file",
            "gateway-token",
            *(("--browser-origin", browser_origin) if browser_origin else ()),
        )
    )
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "services.agent_runner.agent_host.invocation.host_runtime",
        "--home",
        str(home),
        "--config",
        str(config),
        *browser,
        env=env,
        stdout=log,
        stderr=asyncio.subprocess.STDOUT,
    )


@asynccontextmanager
async def serve_fixture(
    home: Path,
    log_name: str,
    start: Callable[[dict[str, str], BinaryIO], Awaitable[asyncio.subprocess.Process]],
) -> AsyncGenerator[asyncio.subprocess.Process]:
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "MEIVA_HOME": str(home),
        "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
    }
    log_path = home / log_name
    with log_path.open("ab") as log:
        process = await start(env, log)
        try:
            yield process
        except BaseException as exc:
            exc.add_note(log_path.read_text(encoding="utf-8", errors="replace")[-8000:])
            if (host_log := home / "logs" / "host.jsonl").is_file():
                exc.add_note(host_log.read_text(encoding="utf-8", errors="replace")[-8000:])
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


async def get_when(
    client: httpx.AsyncClient,
    path: str,
    ready: Callable[[httpx.Response], bool],
    *,
    timeout_s: float = 30.0,
) -> httpx.Response:
    async with asyncio.timeout(timeout_s):
        while True:
            with suppress(httpx.ConnectError):
                response = await client.get(path)
                if ready(response):
                    return response
            await asyncio.sleep(0.05)


def seed_old_publications(home: Path) -> tuple[Path, Path]:
    directory = home / "state" / "agents" / str(AGENT)
    directory.mkdir(parents=True)
    database = directory / "agent.db"
    authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    scope = sha256(b"fixture frozen import").hexdigest()
    created = datetime(2026, 9, 1, tzinfo=UTC)
    # (id, source_key, mode, content, runtime_source_key)
    publications: list[tuple[int, str, str, str | None, bytes | None]] = [
        (12000, "inline", "naive", "A published answer", None),
        (9007199254740993, "ref", "prefix", None, b"A" * 32),
    ]
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        authority.create_schema(conn)
        ensure_publication_schema(conn)
        _ = conn.executemany(
            "INSERT INTO agent_publications "
            "(id, source_key, mode, content, runtime_source_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(*publication, created.isoformat()) for publication in publications],
        )
        for publication_id, _source_key, _mode, content, _ref in publications:
            _ = record_publication_timeline_row(
                conn, publication_id, "publication" if content is not None else "reply"
            )
        import_seen_position(conn, seen_seq=1, latest_delivery_seq=latest_publication_seq)
        _ = conn.execute("CREATE TABLE legacy_offline_scope (scope TEXT) STRICT")
        _ = conn.execute("INSERT INTO legacy_offline_scope VALUES (?)", (scope,))
        _ = conn.execute("""
            CREATE TABLE legacy_offline_facts (
                source_table TEXT, source_key TEXT, source_sha256 TEXT, source_json TEXT
            ) STRICT
            """)
        for publication_id, source_key, mode, content, ref in publications:
            source = json.dumps(
                {
                    "id": publication_id,
                    "agent_id": 28,
                    "created_at": created.isoformat(),
                    "source_key": source_key,
                    "mode": mode,
                    "content": content,
                    "runtime_source_key": None if ref is None else f"\\x{ref.hex()}",
                }
            )
            source_digest = body_digest(
                b'{"table":"agent_publications","row":' + source.encode() + b"}"
            )
            _ = conn.execute(
                "INSERT INTO legacy_offline_facts VALUES ('agent_publications', ?, ?, ?)",
                (json.dumps([publication_id]), source_digest, source),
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
                "origin_sha256": "0" * 64,
                "source_counts": {"agent_publications": 2},
            }
        )
    )
    receipt.chmod(0o600)
    return database, receipt


async def operator_cli(home: Path, *args: str) -> tuple[int, str, str]:
    """Run `meiva agents` against the gateway named in `home/operator.json`."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "cli",
        "agents",
        "--node-config",
        str(home / "operator.json"),
        *args,
        env={
            "HOME": str(home),
            "PATH": os.defpath,
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "MEIVA_HOME": str(home / "absent-legacy-home"),
            "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert not (home / "absent-legacy-home").exists()
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()
