from __future__ import annotations

import hashlib
from pathlib import Path

import httpx

from base.daemon.http_transport import STREAM_CHUNK_BYTES
from meiva_meta_harness.host.net.peer_exchange import peer_headers, read_peer_error_body
from meiva_meta_harness.host_deploy.wire import (
    MAX_DEPLOY_REPLY_BYTES,
    DeployActionRequest,
    deploy_status_error,
)


async def _download_bundle_part(
    client: httpx.AsyncClient,
    url: httpx.URL,
    payload: bytes,
    headers: dict[str, str],
    part_path: Path,
    *,
    expected_sha256: str,
    expected_bytes: int,
) -> None:
    digest = hashlib.sha256()
    received = 0
    async with client.stream(
        "POST",
        url,
        content=payload,
        headers=headers,
        follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            error = await read_peer_error_body(response, MAX_DEPLOY_REPLY_BYTES)
            raise deploy_status_error(response.status_code, error)
        with part_path.open("wb") as handle:
            async for chunk in response.aiter_raw(chunk_size=STREAM_CHUNK_BYTES):
                if not chunk:
                    continue
                received += len(chunk)
                if received > expected_bytes:
                    raise ValueError(
                        f"Bundle stream exceeded expected size ({received} > {expected_bytes})"
                    )
                digest.update(chunk)
                _ = handle.write(chunk)
    if received != expected_bytes:
        raise ValueError(f"Bundle byte count mismatch: got {received}, expected {expected_bytes}")
    actual_sha = digest.hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError(f"Bundle sha256 mismatch: got {actual_sha}, expected {expected_sha256}")


async def stream_bundle_to_disk(
    client: httpx.AsyncClient,
    url: httpx.URL,
    request: DeployActionRequest,
    dest_tar: Path,
    *,
    expected_sha256: str,
    expected_bytes: int,
    bearer_token: str | None = None,
) -> None:
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_tar.with_name(dest_tar.name + ".part")
    headers = peer_headers(bearer_token)
    payload = request.model_dump_json().encode("utf-8")
    try:
        await _download_bundle_part(
            client,
            url,
            payload,
            headers,
            part_path,
            expected_sha256=expected_sha256,
            expected_bytes=expected_bytes,
        )
        _ = part_path.replace(dest_tar)
    except httpx.RequestError as exc:
        part_path.unlink(missing_ok=True)
        raise ConnectionError(str(exc)) from exc
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
