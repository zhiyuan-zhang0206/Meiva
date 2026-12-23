"""A real Agent Host process over a temporary home."""

import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig, NodeConfig

TOKEN = "fixture-only-local-token-bbbbbbbbbbbbbbbb"  # noqa: S105
_MODULE = "meiva_meta_harness.deploy_tools.composition.host_runtime"


def write_bootstrap(path: Path, config: HostConfig) -> None:
    bootstrap = config.model_dump_json(include=set(NodeConfig.model_fields))
    _ = path.write_text(bootstrap, encoding="utf-8")


@asynccontextmanager
async def booted_host(
    home: Path,
    config: Path,
    port: int,
    log: str,
    *,
    browser: int | None = None,
    account: Path | None = None,
) -> AsyncGenerator[httpx.AsyncClient]:
    """Serve `home` in the user account `account`, or in an account whose home it also is."""
    origin = f"http://127.0.0.1:{port if browser is None else browser}"
    browser_args = (
        ()
        if browser is None
        else (
            "--browser-port",
            str(browser),
            "--browser-origin",
            origin,
        )
    )
    with (home / log).open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            _MODULE,
            "--home",
            str(home),
            "--config",
            str(config),
            *browser_args,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            env={
                "HOME": str(home if account is None else account),
                "PATH": os.defpath,
                "MEIVA_HOME": str(home),
                "MEIVA_CONFIG_FETCH": "skip",
            },
        )
        try:
            async with httpx.AsyncClient(
                base_url=origin,
                timeout=30,
                trust_env=False,
                headers={"Authorization": f"Bearer {TOKEN}", "X-Meiva-Browser-Origin": origin},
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
