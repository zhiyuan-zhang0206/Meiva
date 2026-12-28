"""Socket client for the desktop MCP daemons' line protocol."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

LINE_LIMIT = 64 * 1024 * 1024

# meiva:note
# How long a desktop MCP route waits for its daemon to answer one call (seconds).
CONNECT_TIMEOUT_S = 60.0


class NotDeliveredError(Exception):
    """No byte of the request left, so it is safe to send it again on a new connection."""


def _decode_response_object(line: bytes) -> dict[str, object]:
    decoded = object_of(json.loads, line)
    if not is_object_dict(decoded):
        raise ValueError("expected a JSON object")
    return decoded


async def dial_unix_socket(
    sock: str,
    *,
    service_label: str,
    line_limit: int = LINE_LIMIT,
    attempts: int = 10,
    delay: float = 0.5,
    asleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    last: OSError | None = None
    for attempt in range(attempts):
        try:
            return await asyncio.open_unix_connection(path=sock, limit=line_limit)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            last = exc
        if attempt + 1 < attempts:
            await asleep(delay)
    raise ConnectionError(f"{service_label} not reachable at {sock}: {last}")


class SocketLink:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        service_label: str,
        timeout_reader: Callable[[], float],
        extra_fields: Mapping[str, object],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._service_label = service_label
        self._timeout_reader = timeout_reader
        self._extra_fields = extra_fields
        self._lock = asyncio.Lock()
        self._id = 0

    async def request(self, payload: dict[str, object]) -> object:
        async with self._lock:
            self._id += 1
            request = {"id": self._id, **payload, **self._extra_fields}
            encoded = (json.dumps(request, ensure_ascii=False) + "\n").encode()

            async def roundtrip() -> object:
                if self._writer.is_closing():
                    raise NotDeliveredError("socket closed before write")
                self._writer.write(encoded)
                # meiva:note
                # asyncio sends at once inside write(), and closes the transport there only when
                # that first send failed: the daemon restarted while this link was idle. After a
                # partial send the transport is still open here, and a later failure is not retried.
                if self._writer.is_closing():
                    raise NotDeliveredError("socket closed before the first byte was sent")
                await self._writer.drain()

                line = await self._reader.readline()
                if not line:
                    raise ConnectionError(f"{self._service_label} closed the connection")
                resp = _decode_response_object(line)
                if resp.get("id") != self._id:
                    raise RuntimeError(
                        f"{self._service_label} response id {resp.get('id')} != request {self._id}"
                    )
                if resp.get("ok") is not True:
                    raise RuntimeError(resp.get("error", f"{self._service_label} error"))
                return resp.get("result")

            return await asyncio.wait_for(roundtrip(), timeout=self._timeout_reader())

    def close(self) -> None:
        with suppress(OSError):
            self._writer.close()
