from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from base.api_contracts.host.capabilities.host_capability_wire import HOST_SDK_FRAME_LIMIT
from base.paths import run_dir

from .host_sdk import HostSDKServer


def host_sdk_socket_path(home: Path, lifetime: AsyncExitStack) -> Path:
    path = run_dir(home) / "host-sdk.sock"
    if len(os.fsencode(path)) < 104:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path
    directory = lifetime.enter_context(TemporaryDirectory(prefix="meiva-host-sdk.", dir="/tmp"))
    return Path(directory).resolve() / path.name


@asynccontextmanager
async def serve_host_sdk(sdk: HostSDKServer, *, euid: int) -> AsyncGenerator[HostSDKServer]:
    path = sdk.path
    if path.parent.resolve() != path.parent or len(os.fsencode(path)) >= 104:
        raise ValueError("Host SDK socket requires a short canonical Node run directory")
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != euid:
            raise ValueError("Host SDK socket path already names an unrelated file")
        path.unlink()
    server = await asyncio.start_unix_server(
        sdk.handle, path, start_serving=False, limit=HOST_SDK_FRAME_LIMIT
    )
    identity = path.lstat()
    try:
        async with server:
            path.chmod(0o600)
            await server.start_serving()
            yield sdk
    finally:
        with suppress(FileNotFoundError):
            if os.path.samestat(identity, path.lstat()):
                path.unlink()
