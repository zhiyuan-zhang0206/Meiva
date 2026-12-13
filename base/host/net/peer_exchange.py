import httpx


class PeerReplyTooLargeError(ValueError): ...


async def post_peer_bytes(
    client: httpx.AsyncClient, url: httpx.URL, payload: bytes, *, limit: int
) -> bytes:
    raw = bytearray()
    try:
        async with client.stream(
            "POST",
            url,
            content=payload,
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ConnectionError("peer refused or could not satisfy the request")
            async for part in response.aiter_raw(chunk_size=65536):
                if len(raw) + len(part) > limit:
                    raise PeerReplyTooLargeError("peer reply exceeds the limit")
                raw.extend(part)
    except httpx.RequestError as exc:
        raise ConnectionError("peer exchange failed") from exc
    return bytes(raw)
