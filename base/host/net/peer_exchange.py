import httpx


class PeerHTTPStatusError(ConnectionError):
    def __init__(self, status: int) -> None:
        super().__init__("peer refused or could not satisfy the request")
        self.status = status


class PeerReplyTooLargeError(ValueError): ...


async def post_peer_bytes(
    client: httpx.AsyncClient,
    url: httpx.URL,
    payload: bytes,
    *,
    limit: int,
    bearer_token: str | None = None,
    peer_host: str | None = None,
) -> bytes:
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if peer_host is not None:
        headers["X-Meiva-Peer-Host"] = peer_host
    raw = bytearray()
    try:
        async with client.stream(
            "POST",
            url,
            content=payload,
            headers=headers,
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise PeerHTTPStatusError(response.status_code)
            async for part in response.aiter_raw(chunk_size=65536):
                if len(raw) + len(part) > limit:
                    raise PeerReplyTooLargeError("peer reply exceeds the limit")
                raw.extend(part)
    except httpx.RequestError as exc:
        raise ConnectionError("peer exchange failed") from exc
    return bytes(raw)
