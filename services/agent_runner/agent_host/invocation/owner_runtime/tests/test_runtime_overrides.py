import asyncio
import os
import shlex
import stat
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.owner_runtime.config import read_config

from .birth_fixture import birth_fixture

_TOKEN = "fixture-only-local-token-aaaaaaaaaaaaaaaa"  # noqa: S105
_RUNTIME = "/owner-local/agents/runtime"
_OWNER = "services.agent_runner.agent_host.invocation.owner_runtime"


@asynccontextmanager
async def _owner(home: Path, config: Path, port: int) -> AsyncGenerator[httpx.AsyncClient]:
    with (home / "owner.log").open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            _OWNER,
            "--home",
            str(home),
            "--config",
            str(config),
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
            env={"HOME": str(home), "PATH": os.defpath},
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=2, trust_env=False
            ) as client:
                for _ in range(200):
                    assert process.returncode is None
                    try:
                        reply = await client.get("/healthz")
                    except httpx.RequestError:
                        await asyncio.sleep(0.05)
                        continue
                    assert reply.status_code == 200
                    break
                else:
                    pytest.fail("Owner listener is unavailable")
                yield client
        except BaseException as error:
            error.add_note((home / "owner.log").read_text(errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 15)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()
                    raise


async def _assert_roster(
    client: httpx.AsyncClient,
    harness: Harness,
    model: str,
    effort: str | None,
) -> None:
    reply = await client.post("/owner-local/roster", json={})
    assert reply.status_code == 200, reply.text
    assert reply.json()["agents"][0]["harness"] == harness.value
    assert reply.json()["agents"][0]["host_model"] == {"model": model, "reasoning_effort": effort}


async def test_owner_runtime_changes_live_and_survives_restart(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    config = raw.model_copy(
        update={
            "agents": [entry.model_copy(update={"model": "claude-fixture"})],
            "port": unused_tcp_port,
            "codex": raw.claude,
        }
    )
    original = config.model_dump_json()
    _ = request.config.write_text(original)
    agent = str(entry.agent)

    async with _owner(request.home, request.config, config.port) as client:
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 401
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"harness": "antigravity", "model": "gemini-4-neon"},
            },
        )
        assert reply.status_code == 400
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {
                    "harness": "codex",
                    "model": "gpt-6.3-astra",
                    "reasoning_effort": "xhigh",
                },
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.3-astra", "xhigh")
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"model": "gpt-6.2-sol", "reasoning_effort": "low"},
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")

    database = request.home / "state" / "runtime-overrides.sqlite3"
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    async with _owner(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
    assert request.config.read_text() == original


async def _wait_for_launch(marker: Path) -> str:
    for _ in range(100):
        if marker.is_file() and (args := marker.read_text()):
            return args
        await asyncio.sleep(0.05)
    pytest.fail("Provider did not launch")


async def test_owner_conflicts_with_runtime_change_during_an_actual_turn(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    executable = tmp_path / "claude"
    workspace = shlex.quote(str(entry.workspace))
    _ = executable.write_text(
        "#!/bin/sh\ncase \"$1\" in -v|--version) echo '2.1.322 (Claude Code)'; exit 0;; esac\n"
        f"cd {workspace} || exit 1\nprintf '%s\\n' \"$@\" > provider-args.tmp && mv provider-args.tmp provider-args\n"
        "while [ ! -e release-provider ]; do sleep 0.05; done\n"
    )
    executable.chmod(0o700)
    config = raw.model_copy(
        update={
            "port": unused_tcp_port,
            "claude": executable,
            "codex": raw.claude,
            "agents": [entry.model_copy(update={"harness": Harness.CODEX})],
        }
    )
    _ = request.config.write_text(config.model_dump_json())
    agent = str(entry.agent)

    async with _owner(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        pin = {"harness": "claude_code", "model": "claude-hot-override", "reasoning_effort": "high"}
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": pin})
        assert reply.status_code == 200, reply.text
        reply = await client.post(
            "/owner-local/inbox",
            json={
                "agent": agent,
                "operation_key": "node-send-v2:0190a000-0000-4840-8b4d-71db5a30c58f",
                "content": "hold this turn",
            },
        )
        assert reply.status_code in (200, 202), reply.text
        reply_inbox = reply.json()["inbox_id"]
        try:
            args = await _wait_for_launch(entry.workspace / "provider-args")
            assert "claude-hot-override" in args
            for override in (None, {"model": "claude-midturn"}):
                reply = await client.post(_RUNTIME, json={"agent": agent, "override": override})
                assert reply.status_code == 409, reply.text
            await _assert_roster(client, Harness.CLAUDE_CODE, "claude-hot-override", "high")
        finally:
            cancelled = await client.post(
                "/owner-local/cancel",
                json={
                    "agent": agent,
                    "inbox_id": str(reply_inbox),
                    "generation": 0,
                },
            )
            (entry.workspace / "release-provider").touch()
            assert cancelled.status_code == 200, cancelled.text


def test_runtime_overrides_migrates_legacy_table_idempotently(tmp_path: Path) -> None:
    import json
    import sqlite3

    from base.db.sqlite.write import read_transaction, write_transaction
    from services.agent_runner.agent_host.invocation.owner_runtime.interactions.runtime_overrides import (
        RuntimePin,
        RuntimeStore,
    )

    from .birth_fixture import birth_writer

    request, entry = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    writes = birth_writer(request, config)
    db_path = writes.node.node_database.with_name("runtime-overrides.sqlite3")
    pin_json = json.dumps({"harness": "claude_code", "model": "claude-legacy-pin"})

    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            """
            CREATE TABLE owner_runtime_overrides (
                agent TEXT PRIMARY KEY,
                pin TEXT,
                switched INTEGER NOT NULL CHECK (switched IN (0, 1))
            ) STRICT
            """
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            "INSERT INTO owner_runtime_overrides (agent, pin, switched) VALUES (?, ?, 0)",
            (str(entry.agent), pin_json),
        )

    store = RuntimeStore(writes, config)
    _ = store.load()
    assert store.saved[entry.agent].pin == RuntimePin(
        harness=Harness.CLAUDE_CODE, model="claude-legacy-pin"
    )
    # Second load is idempotent.
    _ = RuntimeStore(writes, config).load()

    from base.host.boundary.untyped import object_sequence

    with read_transaction(db_path, timeout_s=2) as conn:
        tables = {
            row[0]
            for row in object_sequence(
                conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
            )
            if isinstance(row, tuple) and isinstance(row[0], str)
        }
        # domain-owner-ok: sqlite migration from legacy owner schema
        assert "owner_runtime_overrides" not in tables
        assert "host_runtime_overrides" in tables
        assert conn.execute(
            "SELECT agent, pin, switched FROM host_runtime_overrides"
        ).fetchall() == [(str(entry.agent), pin_json, 0)]

    with (
        pytest.raises(sqlite3.OperationalError),
        read_transaction(db_path, timeout_s=2) as conn,
    ):
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute("SELECT 1 FROM owner_runtime_overrides")
