"""Process-table ownership for an async stdio child with an EOF shutdown request."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress

from base.host.env.process_lifecycle import (
    ProcessKind,
    StopRequest,
    StopTarget,
    spawn_plan,
    stop_plan,
)


@asynccontextmanager
async def open_stdio_child(
    kind: ProcessKind,
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    limit: int,
) -> AsyncGenerator[tuple[asyncio.StreamWriter, asyncio.StreamReader]]:
    """Provide the protocol pipes, then close stdin and reap the child or force-stop it."""
    plan = stop_plan(kind)
    if plan.request is not StopRequest.STDIN_EOF or plan.target is not StopTarget.PID:
        raise ValueError(f"{kind.value} is not a PID child with an EOF shutdown request")
    child = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=spawn_plan(kind).start_new_session,
        limit=limit,
    )
    try:
        if child.stdin is None or child.stdout is None:
            raise RuntimeError("Stdio child pipes unavailable")
        yield child.stdin, child.stdout
    finally:
        if child.stdin is not None:
            child.stdin.close()
        try:
            async with asyncio.timeout(plan.request_grace_s):
                _ = await child.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                child.send_signal(plan.kill_signal)
            async with asyncio.timeout(plan.kill_wait_s):
                _ = await child.wait()
