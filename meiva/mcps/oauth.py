"""OAuth 2.1 (authorization code + PKCE) support for remote MCP servers.

The MCP daemon connects to hosted Streamable HTTP servers. Servers that
require OAuth (Google-flavoured authorization-code flows, RFC 8414 resource
metadata discovery) get an `httpx2.Auth` provider built here: on a 401 the
provider discovers the authorization server, registers this client (RFC
7591), opens the user's browser at the authorization URL, receives the code
on a loopback callback, exchanges it for tokens and stores them — and
refreshes them transparently afterwards.

Browser session note: the daemon runs on the user's headed machine, so the
authorization URL opens in the user's Chrome (already logged into Google
etc.) — the flow is exactly "log in with Google" in a normal browser.

Concurrency: one in-flight authorization per server, guarded by an
asyncio.Lock. While a flow is pending, other connections for that server
wait on the lock; when it finishes (tokens stored), they proceed with the
cached client. A failed flow releases the lock and surfaces the error.

Tokens persist per server at `$MEIVA_HOME/mcp_oauth/<server>.json` (0600),
so authorization happens once per server, not per daemon restart.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path

import httpx2
from loguru import logger
from mcp.client.auth import AuthorizationCodeResult
from mcp.client.auth.oauth2 import OAuthContext
from mcp.client.auth.utils import issuers_match
from mcp.shared.auth import OAuthClientInformationFull, OAuthMetadata, OAuthToken
from pydantic import AnyUrl

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

# Loopback callback port for the authorization-code redirect. It is part of the
# registered redirect_uris (OAuth requires exact-match redirect URIs), so it is
# a fixed constant, not a random port: the client metadata is minted once per
# server and reused (persisted with the tokens). If the port is taken, fail
# fast rather than register a redirect URI the callback can never receive.
OAUTH_CALLBACK_PORT = 8931
_OAUTH_CALLBACK_PATH = "/callback"

# How long an authorization flow may take (the user has to click through a
# browser). Longer than the generic connect timeout on purpose: an in-flight
# authorization must not be cut off by the request path's own timeout.
OAUTH_FLOW_TIMEOUT_S = 600.0

# OAuth client identity registered with authorization servers (RFC 7591).
_CLIENT_NAME = "Meiva MCP Daemon"


# meiva:note
# Persist OAuth tokens + registered client info per server in `<home>/mcp_oauth/`.
class FileTokenStorage:
    def __init__(self, server: str, *, home: Path) -> None:
        self._path = home / "mcp_oauth" / f"{server}.json"

    def _read(self) -> dict[str, object]:
        if not self._path.is_file():
            return {}
        try:
            data = object_of(json.loads, self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        return data if is_object_dict(data) else {}

    def _write(self, data: Mapping[str, object]) -> None:
        # Created 0600 from the start (audit round-2 security P3): these files
        # hold OAuth tokens, and a write-then-chmod leaves a 0644 window under
        # a permissive umask. os.open's mode is subject to umask, which can
        # only remove bits — the result is always 0600 or stricter.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))

    async def get_tokens(self) -> OAuthToken | None:
        data = self._read().get("tokens")
        return OAuthToken.model_validate(data) if data else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._read()
        data["tokens"] = tokens.model_dump(mode="json")
        self._write(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        data = self._read().get("client_info")
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._read()
        data["client_info"] = client_info.model_dump(mode="json")
        self._write(data)


class CallbackServer:
    """One-shot loopback HTTP server that captures the authorization redirect.

    Binds 127.0.0.1 only. Serves the redirect URI once, parses
    code/state/iss out of the query, shows a "you can close this tab" page,
    then shuts down.
    """

    def __init__(self, port: int = OAUTH_CALLBACK_PORT) -> None:
        self.port = port
        self._result: asyncio.Future[AuthorizationCodeResult] | None = None

    async def wait_for_callback(self) -> AuthorizationCodeResult:
        """Start serving on the loopback port and await one callback.

        Raises:
            OSError: the port is already bound (another process owns it).
        """
        self._result = asyncio.get_running_loop().create_future()

        async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                line = await reader.readline()
                if not line:
                    # EOF without a request line (health probe / stray connect) —
                    # not an authorization callback; ignore it.
                    writer.close()
                    return
                parts = line.decode("utf-8", "replace").split(" ")
                path = parts[1] if len(parts) > 1 else "/"
                # Drain the rest of the request so the client sees a complete response.
                while True:
                    h = await reader.readline()
                    if h in (b"\r\n", b"\n", b""):
                        break
                body = (
                    b"<html><body><h2>Authorization complete</h2>"
                    b"<p>You can close this tab and return to Meiva.</p></body></html>"
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
                writer.close()
                with suppress(OSError):  # the browser already dropped the connection
                    await writer.wait_closed()

                from urllib.parse import parse_qs, urlparse

                from mcp.client.auth import OAuthFlowError

                fut = self._result
                if fut is None:
                    return
                query = parse_qs(urlparse(path).query)
                code = query.get("code", [None])[0]
                if not code:
                    fut.set_exception(OAuthFlowError("authorization callback missing 'code'"))
                    return
                fut.set_result(
                    AuthorizationCodeResult(
                        code=code,
                        state=query.get("state", [None])[0],
                        iss=query.get("iss", [None])[0],
                    )
                )
            except Exception as e:
                fut = self._result
                if fut is not None and not fut.done():
                    fut.set_exception(e)
                else:
                    logger.opt(exception=True).warning(
                        "[mcp-oauth] callback handler failed after the authorization flow settled"
                    )

        server = await asyncio.start_server(_handle, "127.0.0.1", self.port)
        try:
            return await asyncio.wait_for(self._result, timeout=OAUTH_FLOW_TIMEOUT_S)
        finally:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                logger.opt(exception=True).warning(
                    "[mcp-oauth] closing the callback server failed; the flow result is unaffected"
                )

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}{_OAUTH_CALLBACK_PATH}"


async def _open_browser(auth_url: str, *, open_browser: Callable[[str], object]) -> None:
    """Open the authorization URL in the user's browser (their logged-in Chrome).

    Falls back to logging the URL when no browser can be launched — the URL is
    still printed so a headless user can paste it manually.
    """
    logger.info(f"[mcp-oauth] open authorization URL: {auth_url}")
    try:
        _ = open_browser(auth_url)
    except Exception:
        logger.warning("[mcp-oauth] could not open a browser; authorize at: " + auth_url)


# meiva:note
# Google's protected-resource path reaches the SDK's strict issuer validator instead of its
# root-origin tolerance. Keep the two bound copies patched, but use the SDK's own issuers_match:
# only an origin with and without one trailing slash may differ; path issuers stay exact. No
# SDK seam reaches this check (the flow calls the module-level validator it bound at import, and
# the provider's `_expected_issuer` cannot know the form the metadata will declare), so the patch
# stays. Installing twice does not stack a second wrapper; the SDK's own function stays reachable
# as `__wrapped__`, which is how the test guard puts the SDK back between tests.
def install_issuer_normalization() -> None:
    import mcp.client.auth.oauth2 as _oauth2
    import mcp.client.auth.utils as _utils

    original_utils = _utils.validate_metadata_issuer
    if not hasattr(original_utils, "__wrapped__"):
        _utils.validate_metadata_issuer = _tolerant_validator(original_utils)  # pyright: ignore[reportAttributeAccessIssue]
    original_oauth2 = _oauth2.validate_metadata_issuer  # pyright: ignore[reportPrivateImportUsage]
    if not hasattr(original_oauth2, "__wrapped__"):
        _oauth2.validate_metadata_issuer = _tolerant_validator(original_oauth2)  # pyright: ignore[reportAttributeAccessIssue, reportPrivateImportUsage]


def _tolerant_validator(
    original: Callable[[OAuthMetadata, str], None],
) -> Callable[[OAuthMetadata, str], None]:
    @functools.wraps(original)
    def _patched(oauth_metadata: OAuthMetadata, expected_issuer: str) -> None:
        normalized_validate_issuer(oauth_metadata, expected_issuer)

    return _patched


def normalized_validate_issuer(oauth_metadata: OAuthMetadata, expected_issuer: str) -> None:
    from mcp.client.auth.exceptions import OAuthFlowError

    if not issuers_match(str(oauth_metadata.issuer), expected_issuer):
        raise OAuthFlowError(
            f"Authorization server metadata issuer mismatch: "
            f"{oauth_metadata.issuer} != {expected_issuer}"
        )


# meiva:note
# Drop the duplicate body ``client_id`` on client_secret_basic requests.
#
# The SDK's ``OAuthContext.prepare_token_auth`` leaves the form body's
# ``client_id`` in place when the registered auth method is
# ``client_secret_basic`` (only ``client_secret`` is stripped; both the
# authorization-code exchange and the refresh request seed ``client_id``
# into the body). RFC 6749 §2.3.1 puts the client identity entirely in the
# Basic header for that method, and Notion's token endpoint rejects the
# duplicate outright (HTTP 400). Notion's /register endpoint returns
# ``client_secret_basic`` + a real secret no matter what was requested, so
# every Meiva->Notion flow reaches this path. Tracked upstream:
# modelcontextprotocol/python-sdk (prepare_token_auth — still
# unfixed on main as of 2026-08-30). Round-2 of the same class of fix as
# ``install_issuer_normalization``. Installing twice does not stack a second
# wrapper; the SDK's own function stays reachable as ``__wrapped__``, which is
# how the test guard puts the SDK back between tests.
def install_token_auth_basic_shim() -> None:
    import mcp.client.auth.oauth2 as _oauth2

    original = _oauth2.OAuthContext.prepare_token_auth
    if hasattr(original, "__wrapped__"):
        return

    @functools.wraps(original)
    def _patched(
        self: OAuthContext, data: dict[str, str], headers: dict[str, str] | None = None
    ) -> tuple[dict[str, str], dict[str, str]]:
        data, headers = original(self, data, headers)
        info = self.client_info
        if (
            info is not None
            and getattr(info, "token_endpoint_auth_method", None) == "client_secret_basic"
            and info.client_secret
        ):
            data.pop("client_id", None)
        return data, headers

    _oauth2.OAuthContext.prepare_token_auth = _patched


async def oauth_http_client(
    url: str,
    server: str,
    locks: dict[str, asyncio.Lock],
    home: Path,
    *,
    open_browser: Callable[[str], object],
) -> httpx2.AsyncClient:
    """Build an httpx2.AsyncClient whose auth is the MCP OAuth provider.

    Serialized per server: while one connection is running the authorization
    flow, concurrent connections for the same server wait on the lock (their
    own 401 will reuse the tokens once stored). Returns the client; the caller
    owns its lifecycle.

    Raises:
        OSError: the loopback callback port is unavailable.
        OAuthFlowError / OAuthTokenError: the flow failed (user denied,
            endpoint misbehaved, token exchange failed).
    """
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import (
        create_mcp_http_client,  # pyright: ignore[reportPrivateImportUsage] — re-exported from mcp.shared._httpx_utils
    )
    from mcp.shared.auth import OAuthClientMetadata

    install_issuer_normalization()
    install_token_auth_basic_shim()
    lock = locks.setdefault(server, asyncio.Lock())
    async with lock:
        storage = FileTokenStorage(server, home=home)
        callback = CallbackServer()

        async def _redirect_handler(auth_url: str) -> None:
            await _open_browser(auth_url, open_browser=open_browser)

        async def _callback_handler() -> AuthorizationCodeResult:
            return await callback.wait_for_callback()

        provider = OAuthClientProvider(
            server_url=url,
            client_metadata=OAuthClientMetadata(
                client_name=_CLIENT_NAME,
                redirect_uris=[AnyUrl(callback.redirect_uri)],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            ),
            storage=storage,
            redirect_handler=_redirect_handler,
            callback_handler=_callback_handler,
        )
        return create_mcp_http_client(auth=provider)
