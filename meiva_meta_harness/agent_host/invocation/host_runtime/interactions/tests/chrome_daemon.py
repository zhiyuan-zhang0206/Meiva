"""A stand-in for the browser daemon's socket: one tool, which answers with an image."""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import TypeAdapter

_REQUEST = TypeAdapter(dict[str, object])
IMAGE = {"type": "image", "data": "aGk=", "mimeType": "image/png"}
_TOOL = {
    "name": "take_screenshot",
    "inputSchema": {"type": "object", "properties": {"format": {"type": "string"}}},
}


@asynccontextmanager
async def fake_chrome_daemon(path: Path) -> AsyncGenerator[list[dict[str, object]]]:
    """Listen on `path`; yields the requests received."""
    seen: list[dict[str, object]] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            request = _REQUEST.validate_json(line)
            seen.append(request)
            listing = request["method"] == "list_tools"
            result = [_TOOL] if listing else {"content": [IMAGE], "isError": False}
            reply: dict[str, object] = {"id": request["id"], "ok": True, "result": result}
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
