import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.host_runtime.config import read_config

from .birth_fixture import fixture_registry
from .registry_fixture import keep_only_the_bootstrap, legacy_home

_TOKEN = "fixture-only-local-token-bbbbbbbbbbbbbbbb"  # noqa: S105
_HOST = "services.agent_runner.agent_host.invocation.host_runtime"
_ROSTER = TypeAdapter(dict[str, list[dict[str, JsonValue]]])


@asynccontextmanager
async def _host(home: Path, config: Path, port: int, log: str) -> AsyncGenerator[httpx.AsyncClient]:
    with (home / log).open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            _HOST,
            "--home",
            str(home),
            "--config",
            str(config),
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            env={"HOME": str(home), "PATH": os.defpath},
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}",
                timeout=30,
                trust_env=False,
                headers={"Authorization": f"Bearer {_TOKEN}"},
            ) as client:
                for _ in range(2400):
                    assert process.returncode is None
                    try:
                        reply = await client.get("/healthz")
                    except httpx.RequestError:
                        await asyncio.sleep(0.05)
                        continue
                    assert reply.status_code == 200
                    break
                else:
                    pytest.fail("Agent Host listener is unavailable")
                yield client
        except BaseException as error:
            error.add_note((home / log).read_text(errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 60)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()
                    raise


async def _roster(client: httpx.AsyncClient) -> dict[str, JsonValue]:
    reply = await client.post("/host-local/roster", json={})
    assert reply.status_code == 200, reply.text
    rows = _ROSTER.validate_json(reply.content)["agents"]
    return {str(row["agent"]): row.get("alias") for row in rows}


async def test_migrated_home_boots_with_the_same_roster_and_aliases(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, legacy = legacy_home(tmp_path, agents=200, routes=200, active=20)
    _ = legacy.local_token_file.write_text(_TOKEN)
    legacy.local_token_file.chmod(0o600)
    config = legacy.model_copy(update={"port": unused_tcp_port})
    _ = request.config.write_text(config.model_dump_json(exclude_unset=True))
    home = request.home.resolve()

    async with _host(home, request.config, config.port, "host-legacy.log") as client:
        before = await _roster(client)
    assert len(before) == 21
    assert before[str(legacy.agents[20].agent)] == 1019

    original_size = request.config.stat().st_size
    bootstrap_size = keep_only_the_bootstrap(fixture_registry(home), request.config)
    assert bootstrap_size < 2048 < original_size
    assert read_config(request.config, home=home) == config
    async with _host(home, request.config, config.port, "host-migrated.log") as client:
        after = await _roster(client)
    assert after == before
    assert len(request.config.read_bytes()) == bootstrap_size


@pytest.mark.parametrize(
    ("failure", "sdk", "diagnostic"),
    [
        ("binary", False, "an existing absolute executable file is required"),
        ("binary", True, "an existing absolute executable file is required"),
        ("workspace", False, "an existing absolute directory is required"),
        ("provider-home", False, "File exists"),
        ("provider-link", False, "Symlink loop"),
    ],
)
async def test_bad_external_agent_stays_offline_while_host_serves(
    tmp_path: Path, unused_tcp_port: int, failure: str, sdk: bool, diagnostic: str
) -> None:
    request, legacy = legacy_home(tmp_path, agents=1, routes=0, active=1)
    home = request.home.resolve()
    healthy, broken = legacy.agents
    executable = home / "missing-codex" if failure == "binary" else legacy.claude
    workspace = home / "missing-workspace" if failure == "workspace" else broken.workspace
    broken = broken.model_copy(update={"harness": Harness.CODEX, "workspace": workspace})
    if failure == "provider-home":
        (home / ".codex").rmdir()
        _ = (home / ".codex").write_text("a file cannot be a provider home")
    if failure == "provider-link":
        (home / ".codex").rmdir()
        (home / ".codex").symlink_to(".codex")
    config = legacy.model_copy(
        update={
            "agents": [healthy, broken],
            "codex": executable,
            "port": unused_tcp_port,
            "enable_sdk": sdk,
            "node_key_file": request.key_file,
            "workspace_root": request.workspace_root,
        }
    )
    _ = config.local_token_file.write_text(_TOKEN)
    config.local_token_file.chmod(0o600)
    _ = request.config.write_text(config.model_dump_json(exclude_unset=True))

    async with _host(home, request.config, config.port, "host-with-broken-agent.log") as client:
        assert set(await _roster(client)) == {str(healthy.agent)}
        log = (home / "logs" / "host.jsonl").read_text()
        assert f"Agent {broken.agent} stays inactive" in log and diagnostic in log
