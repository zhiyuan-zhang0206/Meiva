"""A real Agent Host process over a temporary home."""

import asyncio
import os
import sys
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from types import MappingProxyType

import httpx
import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig, NodeConfig
from meiva_meta_harness.deploy_tools.composition.tests.watched_host import (
    assert_opened_off_the_loop,
    watched_host,
)

TOKEN = "fixture-only-local-token-bbbbbbbbbbbbbbbb"  # noqa: S105

CODEX_MODELS = {"gpt-6.3-astra": ("high", "xhigh"), "gpt-6.2-sol": ("low", "high")}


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
    options: tuple[str, ...] = (),
    env: Mapping[str, str] = MappingProxyType({}),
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
            *watched_host(home),
            "--config",
            str(config),
            *browser_args,
            *options,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            env={
                "HOME": str(home if account is None else account),
                "PATH": os.defpath,
                "MEIVA_HOME": str(home),
                "MEIVA_CONFIG_FETCH": "skip",
                **env,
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
    assert_opened_off_the_loop(home)


def signed_in_codex(tmp_path: Path) -> Path:
    """A codex that is signed in and lists its models, and exits when asked to run a turn."""
    models = [
        {"id": model, "supportedReasoningEfforts": [{"reasoningEffort": e} for e in efforts]}
        for model, efforts in CODEX_MODELS.items()
    ]
    replies = {
        "initialize": {},
        "account/read": {"account": {"type": "chatgpt"}},
        "model/list": {"data": models},
    }
    executable = tmp_path / "codex"
    _ = executable.write_text(
        f"#!{sys.executable}\nREPLIES = {replies!r}\n"
        """import json
import sys

if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)
for line in sys.stdin:
    frame = json.loads(line)
    if "id" not in frame:
        continue
    if frame["method"] not in REPLIES:
        sys.exit(1)
    print(json.dumps({"id": frame["id"], "result": REPLIES[frame["method"]]}), flush=True)
"""
    )
    executable.chmod(0o700)
    return executable
