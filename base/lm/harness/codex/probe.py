from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import NamedTuple

from base.host.env.process_lifecycle import ProcessKind, stop_plan
from base.lm.harness.codex.app_server.config import CodexConfig
from base.lm.harness.codex.app_server.requests import INITIALIZED, initialize_request
from base.lm.harness.codex.app_server.transport import StdioAppServer
from base.lm.harness.codex.frames import JsonObject, JsonRpcError, TransportClosedError

_PROBE_STDERR_LIMIT_BYTES = 64 * 1024


async def probe_rate_limits(
    binary: str,
    *,
    cwd: Path,
    environ: Mapping[str, str],
    timeout: float,
    select_account: Callable[[JsonObject], Awaitable[str | None]],
) -> tuple[str, JsonObject] | None:
    """Read limits for the account key selected from the official account response."""
    server = StdioAppServer(
        (binary, "app-server"),
        cwd=cwd,
        environ=environ,
        stderr=subprocess.DEVNULL,
        probe_stop=stop_plan(ProcessKind.EXTERNAL_PROBE, harness="codex"),
    )
    try:
        async with asyncio.timeout(timeout):
            await server.start()
            _ = await server.request(*initialize_request())
            await server.notify(INITIALIZED)
            account = await server.request("account/read", {"refreshToken": False})
            key = await select_account(account)
            if key is None:
                return None
            limits = await server.request("account/rateLimits/read", None)
            return key, limits
    finally:
        await server.close()


class CodexAppServerProbe(NamedTuple):
    models_page: JsonObject | None
    account_result: JsonObject | None
    account_error: str | None
    account_error_code: int | None
    stderr_text: str


async def _drain_stderr(stream: asyncio.StreamReader | None, *, limit: int) -> str:
    if stream is None:
        return ""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        if total < limit:
            remaining = limit - total
            chunks.append(chunk[:remaining])
            total += min(len(chunk), remaining)
    return b"".join(chunks).decode("utf-8", errors="replace")


# meiva:note
# Probes Codex `account/read` (`refreshToken: False`) and `model/list` inside one app-server
# session while capturing stderr so invalidated refresh tokens are caught without rotating valid
# credentials or spending inference quota.
# meiva:link meiva_meta_harness/docs/agents/harness/availability.md
async def probe_account_and_models(
    binary: str, *, cwd: Path, environ: Mapping[str, str], timeout: float
) -> CodexAppServerProbe:
    config = CodexConfig(cwd=cwd)
    server = StdioAppServer(
        config.command(binary),
        cwd=config.cwd,
        environ=dict(environ),
        stderr=subprocess.PIPE,
        probe_stop=stop_plan(ProcessKind.EXTERNAL_PROBE, harness="codex"),
    )
    models_page: JsonObject | None = None
    account_result: JsonObject | None = None
    account_error: str | None = None
    account_error_code: int | None = None
    stderr_text = ""
    failure: Exception | None = None
    try:
        async with asyncio.timeout(timeout):
            await server.start()
            async with asyncio.TaskGroup() as tg:
                stderr_task = tg.create_task(
                    _drain_stderr(server.stderr, limit=_PROBE_STDERR_LIMIT_BYTES)
                )
                try:
                    _ = await server.request(*initialize_request())
                    await server.notify(INITIALIZED)
                    try:
                        account_result = await server.request(
                            "account/read", {"refreshToken": False}
                        )
                    except JsonRpcError as exc:
                        account_error = exc.message
                        account_error_code = exc.code
                    account_missing = (
                        account_result is not None
                        and account_result.get("account") is None
                        and account_result.get("requiresOpenaiAuth") is True
                    )
                    if not account_missing and (
                        account_error is None or account_error_code == -32601
                    ):
                        models_page = await server.request("model/list", {})
                except (OSError, JsonRpcError, TransportClosedError) as exc:
                    # Raised below: the task group would wrap it in an `ExceptionGroup`.
                    failure = exc
                finally:
                    await server.close()
            stderr_text = stderr_task.result()
    finally:
        await server.close()
    if failure is not None:
        raise failure
    return CodexAppServerProbe(
        models_page=models_page,
        account_result=account_result,
        account_error=account_error,
        account_error_code=account_error_code,
        stderr_text=stderr_text,
    )
