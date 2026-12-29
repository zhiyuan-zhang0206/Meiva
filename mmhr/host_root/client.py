"""Streaming HTTP client for the resident `meiva-root` control-plane API."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Final

import httpx
from pydantic import BaseModel, ValidationError

from base.api_contracts.host.transport.supervisor.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootActivateRequest,
    RootErrorReply,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootStageReply,
    RootStatusReply,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.stop_timing import STOP_UNIT_GRACE_S

from .targets import RootTarget

_UPLOAD_CHUNK_BYTES: Final[int] = 64 * 1024
_HTTP_OVERHEAD_S: Final[float] = 60.0
# The services of a Host stop one after another, and launchd kills each `STOP_UNIT_GRACE_S` after it
# asked it to stop. This is enough for ten that all take that long.
_STOP_SERVICES_S: Final[float] = 10 * STOP_UNIT_GRACE_S
_MAX_ERROR_TEXT_CHARS: Final[int] = 400


class RootClientError(RuntimeError):
    """Error raised when a `meiva-root` HTTP call fails or returns a non-2xx response."""

    def __init__(
        self,
        message: str,
        *,
        node: str,
        url: str,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.node = node
        self.url = url
        self.status_code = status_code


class RootUnreachableError(RootClientError):
    """Raised when a host's resident `meiva-root` daemon cannot be reached over HTTP."""


def _unreachable_error(target: RootTarget, url: str, exc: BaseException) -> RootUnreachableError:
    return RootUnreachableError(
        f"Host {target.node!r} meiva-root is unreachable at {url} ({exc}). "
        f"Run `meiva root install` locally inside a macOS Aqua GUI session on {target.node!r} "
        "(or check `meiva-root` systemd --user on Linux).",
        node=target.node,
        url=url,
    )


def _fallback_error_message(response: httpx.Response) -> str:
    try:
        parsed = object_of(json.loads, response.content)
    except ValueError:
        text = response.text.strip()
        if not text:
            return f"HTTP {response.status_code}"
        return text[:_MAX_ERROR_TEXT_CHARS]
    if is_object_dict(parsed):
        raw_error = parsed.get("error")
        if isinstance(raw_error, str) and raw_error.strip():
            return raw_error.strip()
    return f"HTTP {response.status_code}"


def _extract_error_message(response: httpx.Response) -> str:
    try:
        return RootErrorReply.model_validate_json(response.content).error
    except ValidationError:
        return _fallback_error_message(response)


def _auth_headers(target: RootTarget) -> dict[str, str]:
    return {"Authorization": f"Bearer {target.token}"}


def _iter_file_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as handle:
        while chunk := handle.read(_UPLOAD_CHUNK_BYTES):
            yield chunk


def _parse_reply[TModel: BaseModel](
    target: RootTarget,
    url: str,
    response: httpx.Response,
    model: type[TModel],
) -> TModel:
    if not (200 <= response.status_code < 300):
        detail = _extract_error_message(response)
        raise RootClientError(
            f"Host {target.node!r} ({url}) returned HTTP {response.status_code}: {detail}",
            node=target.node,
            url=url,
            status_code=response.status_code,
        )
    try:
        return model.model_validate_json(response.content)
    except ValidationError as exc:
        raise RootClientError(
            f"Host {target.node!r} ({url}) returned an invalid {model.__name__} response: {exc}",
            node=target.node,
            url=url,
            status_code=response.status_code,
        ) from exc


class RootControlClient:
    """Dependency-injected HTTP client speaking `/root/v1/*` with bearer authentication."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        status_timeout_s: float = 10.0,
        stage_timeout_s: float = 1800.0,
    ) -> None:
        self._owns_client = client is None
        self._client = httpx.Client(trust_env=False) if client is None else client
        self._status_timeout_s = status_timeout_s
        self._stage_timeout_s = stage_timeout_s

    def __enter__(self) -> RootControlClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.close()

    def close(self) -> None:
        """Close the owned `httpx.Client` if created internally."""
        if self._owns_client:
            self._client.close()

    def _send(
        self,
        target: RootTarget,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
        content: Iterator[bytes] | None = None,
        timeout_s: float,
    ) -> httpx.Response:
        url = f"{target.base_url}{path}"
        merged_headers = _auth_headers(target)
        if headers:
            merged_headers.update(headers)
        try:
            return self._client.request(
                method,
                url,
                headers=merged_headers,
                params=params,
                json=json_body,
                content=content,
                timeout=timeout_s,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError) as exc:
            raise _unreachable_error(target, url, exc) from exc
        except httpx.HTTPError as exc:
            raise RootClientError(
                f"Host {target.node!r} request to {url} failed: {exc}",
                node=target.node,
                url=url,
            ) from exc

    def status(self, target: RootTarget, *, timeout_s: float | None = None) -> RootStatusReply:
        """Query `GET /root/v1/status`."""
        effective_timeout = self._status_timeout_s if timeout_s is None else timeout_s
        response = self._send(target, "GET", ROOT_STATUS_PATH, timeout_s=effective_timeout)
        return _parse_reply(
            target, f"{target.base_url}{ROOT_STATUS_PATH}", response, RootStatusReply
        )

    def stop(
        self,
        target: RootTarget,
        req: RootLifecycleRequest,
        *,
        timeout_s: float | None = None,
    ) -> RootLifecycleReply:
        """Invoke `POST /root/v1/stop`."""
        effective_timeout = (
            req.drain_timeout_s + _STOP_SERVICES_S + _HTTP_OVERHEAD_S
            if timeout_s is None
            else timeout_s
        )
        response = self._send(
            target,
            "POST",
            ROOT_STOP_PATH,
            json_body=req.model_dump(mode="json"),
            timeout_s=effective_timeout,
        )
        return _parse_reply(
            target, f"{target.base_url}{ROOT_STOP_PATH}", response, RootLifecycleReply
        )

    def start(
        self,
        target: RootTarget,
        req: RootLifecycleRequest,
        *,
        timeout_s: float | None = None,
    ) -> RootLifecycleReply:
        """Invoke `POST /root/v1/start`."""
        effective_timeout = (
            req.health_timeout_s + req.web_health_timeout_s + _HTTP_OVERHEAD_S
            if timeout_s is None
            else timeout_s
        )
        response = self._send(
            target,
            "POST",
            ROOT_START_PATH,
            json_body=req.model_dump(mode="json"),
            timeout_s=effective_timeout,
        )
        return _parse_reply(
            target, f"{target.base_url}{ROOT_START_PATH}", response, RootLifecycleReply
        )

    def stage(
        self,
        target: RootTarget,
        archive_path: Path,
        *,
        release_sha: str,
        release_id: str,
        include_bridges: bool = True,
        timeout_s: float | None = None,
    ) -> RootStageReply:
        """Stream a release `.tar.gz` archive to `POST /root/v1/stage`."""
        archive_size = archive_path.stat().st_size
        effective_timeout = self._stage_timeout_s if timeout_s is None else timeout_s
        headers = {
            ROOT_RELEASE_SHA_HEADER: release_sha,
            ROOT_RELEASE_ID_HEADER: release_id,
            "Content-Type": "application/gzip",
            "Content-Length": str(archive_size),
        }
        response = self._send(
            target,
            "POST",
            ROOT_STAGE_PATH,
            headers=headers,
            params={"include_bridges": "true" if include_bridges else "false"},
            content=_iter_file_chunks(archive_path),
            timeout_s=effective_timeout,
        )
        return _parse_reply(target, f"{target.base_url}{ROOT_STAGE_PATH}", response, RootStageReply)

    def activate(
        self,
        target: RootTarget,
        req: RootActivateRequest,
        *,
        timeout_s: float | None = None,
    ) -> RootActivateReply:
        """Invoke `POST /root/v1/activate`."""
        effective_timeout = (
            req.drain_timeout_s
            + _STOP_SERVICES_S
            + req.health_timeout_s
            + req.web_health_timeout_s
            + _HTTP_OVERHEAD_S
            if timeout_s is None
            else timeout_s
        )
        response = self._send(
            target,
            "POST",
            ROOT_ACTIVATE_PATH,
            json_body=req.model_dump(mode="json"),
            timeout_s=effective_timeout,
        )
        return _parse_reply(
            target, f"{target.base_url}{ROOT_ACTIVATE_PATH}", response, RootActivateReply
        )


__all__ = ["RootClientError", "RootControlClient", "RootUnreachableError"]
