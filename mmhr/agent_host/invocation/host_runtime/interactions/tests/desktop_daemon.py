"""A socket stand-in for either desktop daemon."""

import asyncio
import json
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import TypeAdapter

_REQUEST = TypeAdapter(dict[str, object])
IMAGE = {"type": "image", "data": "aGk=", "mimeType": "image/png"}
_TOOL: dict[str, object] = {
    "name": "take_screenshot",
    "inputSchema": {"type": "object", "properties": {"format": {"type": "string"}}},
}


@asynccontextmanager
async def fake_desktop_daemon(
    path: Path,
    *,
    tools: Sequence[dict[str, object]] = (_TOOL,),
    starting: int = 0,
    barrier: asyncio.Barrier | None = None,
    result: dict[str, object] | None = None,
) -> AsyncGenerator[list[dict[str, object]]]:
    """Listen on `path` and yield the requests received.

    The first `starting` requests find the upstream session not yet up.
    """
    seen: list[dict[str, object]] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            request = _REQUEST.validate_json(line)
            seen.append(request)
            listing = request["method"] == "list_tools"
            if listing and barrier is not None:
                _ = await barrier.wait()
            response = tools if listing else result or {"content": [IMAGE], "isError": False}
            reply: dict[str, object] = {"id": request["id"], "ok": True, "result": response}
            if len(seen) <= starting:
                reply = {
                    "id": request["id"],
                    "ok": False,
                    "error": "chrome upstream session is down",
                }
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(serve, path=str(path))
    try:
        yield seen
    finally:
        server.close()
        await server.wait_closed()
        path.unlink(missing_ok=True)
