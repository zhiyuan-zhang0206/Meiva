from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Final, Protocol
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from base.api_contracts.host.capabilities.agent.self_capability import canonical_agent_uuid
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from mmhr.browser_http.contracts.routes import (
    MCP,
    OAUTH_AUTHORIZE,
    OAUTH_EXCHANGE,
    OAUTH_REGISTER,
    OAUTH_RESOURCE,
    OAUTH_SCOPED_RESOURCE,
    OAUTH_SERVER,
)

from .principals import GatewayMcpPrincipal, Wakeability

_CODE_TTL_S: Final[float] = 300.0
_ACCESS_TTL_S: Final[float] = 3600.0
_REFRESH_TTL_S: Final[float] = 30 * 86400.0
# Every token opens the whole surface, so this is what is shown and granted whatever a client asks for
# (RFC 6749, section 3.3).
_SCOPE: Final[str] = "mcp:cluster"
_KIND_ACCESS: Final[str] = "access"
_KIND_REFRESH: Final[str] = "refresh"
# Anyone can register, and the URIs are stored and logged. Browsers and servers stop near this length.
_MAX_REDIRECT_URI_CHARS: Final = 2048
_MAX_LOGGED_CHARS: Final = 200
_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OAuthClientInfo:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    agent_uuid: str | None = None
    wakeability: Wakeability = Wakeability.PULL_ONLY


class OAuthStoreProtocol(Protocol):
    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo | None:
        """None when too many clients already wait for their first approval."""
        ...

    def get_client(self, client_id: str) -> OAuthClientInfo | None: ...

    def assign_client_agent(self, client_id: str, agent_uuid: str) -> bool: ...

    def issue_auth_code(
        self,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        expires_at: float,
    ) -> None: ...

    def consume_auth_code(
        self,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        now_ts: float,
    ) -> tuple[str, str, str] | None: ...

    def store_token(
        self,
        *,
        token_hash: str,
        token_kind: str,
        client_id: str,
        scope: str,
        expires_at: float,
        now: str,
    ) -> None: ...

    def verify_token(
        self, *, token_hash: str, token_kind: str, now_ts: float
    ) -> tuple[str, str] | None: ...

    def revoke_token(self, *, token_hash: str) -> None: ...


class _DynamicClientRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    client_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]
    redirect_uris: list[Annotated[str, Field(max_length=_MAX_REDIRECT_URI_CHARS)]] = Field(
        min_length=1, max_length=16
    )


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _quoted(value: str) -> str:
    """What a caller sent, as part of one log line: these routes are open to anyone."""
    return repr(value[:_MAX_LOGGED_CHARS]) if value else "<missing>"


def _validate_redirect_uri(uri: str) -> str:
    cleaned = uri.strip()
    # A URI is ASCII; other characters are percent-encoded, or punycode in a host name. A browser
    # drops a line break and reads a backslash as a slash, so it would go elsewhere than shown.
    if not (cleaned.isascii() and cleaned.isprintable()) or " " in cleaned or "\\" in cleaned:
        raise HTTPException(400, "redirect_uri must be printable ASCII without spaces")
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise HTTPException(400, "Malformed redirect_uri") from exc
    # The user approves the address they read: `https://claude.ai@evil.example` is not claude.ai.
    if "@" in parsed.netloc or "#" in cleaned:
        raise HTTPException(400, "redirect_uri must not contain credentials or a fragment")
    host = (parsed.hostname or "").casefold()
    if parsed.scheme == "https" and bool(host):
        return cleaned
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return cleaned
    raise HTTPException(400, f"Unsupported redirect_uri scheme/host: {uri}")


def _append_query(base_uri: str, params: dict[str, str]) -> str:
    parsed = urlparse(base_uri)
    merged = [*parse_qsl(parsed.query, keep_blank_values=True), *params.items()]
    return urlunparse(parsed._replace(query=urlencode(merged)))


def _render_consent_html(
    *,
    client_name: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    code_challenge_method: str,
    resource: str = "",
    error_message: str | None = None,
) -> str:
    err_html = (
        f"<p style='color:#b91c1c;font-weight:600'>{html.escape(error_message)}</p>"
        if error_message
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Authorize {html.escape(client_name)} - Meiva Agent Network</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;max-width:460px;margin:48px auto;padding:20px;background:#f8fafc;color:#0f172a}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:24px;box-shadow:0 4px 12px rgba(15,23,42,.06)}}
label{{display:block;font-size:13px;font-weight:600;margin-top:16px;margin-bottom:6px}}
input[type=password]{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px}}
.actions{{display:flex;flex-direction:row-reverse;gap:10px;margin-top:20px}}
button{{flex:1;padding:10px 14px;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;border:0}}
.approve{{background:#0f172a;color:#fff}}
.deny{{background:#e2e8f0;color:#334155}}
.meta{{font-size:13px;color:#475569;margin-top:8px}}
</style>
</head>
<body>
<div class="card">
<h2>Meiva Agent Network</h2>
<p><strong>{html.escape(client_name)}</strong> requests access to this Meiva Agent Network.</p>
<div class="meta">Scope: <code>{_SCOPE}</code></div>
<div class="meta">Redirect: <code>{html.escape(redirect_uri)}</code></div>
{err_html}
<form method="post" action="{OAUTH_AUTHORIZE}">
<input type="hidden" name="client_id" value="{html.escape(client_id)}" />
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}" />
<input type="hidden" name="state" value="{html.escape(state)}" />
<input type="hidden" name="code_challenge" value="{html.escape(code_challenge)}" />
<input type="hidden" name="code_challenge_method" value="{html.escape(code_challenge_method)}" />
<input type="hidden" name="resource" value="{html.escape(resource)}" />
<label for="token">Meiva Token</label>
<input id="token" name="gateway_token" type="password" autocomplete="current-password" required />
<div class="actions">
<button class="approve" type="submit" name="decision" value="approve">Approve Access</button>
<button class="deny" type="submit" name="decision" value="deny" formnovalidate>Deny</button>
</div>
</form>
</div>
</body>
</html>"""


def _form_action_source(redirect_uri: str) -> str | None:
    parsed = urlparse(redirect_uri)
    if not parsed.scheme:
        return None
    source = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else f"{parsed.scheme}:"
    if any(ch.isspace() or ch in ";" or ch == "," for ch in source):
        return None
    return source


def _consent_headers(redirect_uri: str) -> dict[str, str]:
    target = _form_action_source(redirect_uri)
    form_action = f"'self' {target}" if target else "'self'"
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; form-action {form_action}; frame-ancestors 'none'",
    }


def _oauth_cors_headers(*, no_store: bool = False) -> dict[str, str]:
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
    }
    if no_store:
        headers["Cache-Control"] = "no-store"
        headers["Pragma"] = "no-cache"
    return headers


def _basic_client_id(authorization: str | None) -> str:
    if not authorization:
        return ""
    scheme, _, encoded = authorization.partition(" ")
    if scheme.casefold() != "basic" or not encoded.strip():
        return ""
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""
    raw_id, _, _ = decoded.partition(":")
    return unquote_plus(raw_id)


def _is_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    return content_type.strip().casefold() == "application/json"


async def _read_token_params(request: Request) -> dict[str, str] | None:
    if _is_json(request):
        try:
            raw = await request.body()
            parsed = object_of(json.loads, raw.decode("utf-8"))
            if not is_object_dict(parsed):
                return None
            params = {key: "" if val is None else str(val) for key, val in parsed.items()}
            # A lone surrogate is valid JSON, but it can be neither hashed nor stored.
            _ = "".join(params.values()).encode("utf-8")
        except (ValueError, RecursionError):
            return None
        return params
    try:
        form = await request.form()
    except ValueError:  # A broken multipart body; Starlette answers only some of them itself.
        return None
    return {key: val if isinstance(val, str) else "" for key, val in form.items()}


@dataclass(frozen=True, slots=True)
class AuthConfig:
    gateway_token_digest: str
    clock: Callable[[], datetime]
    mint_secret: Callable[[], str]
    issuer_url: str | None = None


@dataclass(slots=True)
class McpAuthService:
    config: AuthConfig
    store: OAuthStoreProtocol
    # Exchanges run on worker threads, and the store checks and revokes in two transactions.
    _redeeming: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _now_iso(self) -> str:
        return self.config.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")

    def _now_ts(self) -> float:
        return self.config.clock().timestamp()

    def _resolve_issuer(self, request: Request) -> str:
        if self.config.issuer_url:
            return self.config.issuer_url.rstrip("/")
        forwarded_proto = request.headers.get("x-forwarded-proto")
        forwarded_host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        if forwarded_proto and forwarded_host:
            return f"{forwarded_proto}://{forwarded_host}".rstrip("/")
        return str(request.base_url).rstrip("/")

    def verify_bearer(
        self, authorization: str | None
    ) -> OAuthClientInfo | GatewayMcpPrincipal | None:
        if not authorization:
            return None
        scheme, _, token = authorization.partition(" ")
        if scheme.casefold() != "bearer" or not token:
            return None
        digest = _sha256_hex(token)
        if hmac.compare_digest(digest, self.config.gateway_token_digest):
            return GatewayMcpPrincipal()
        verified = self.store.verify_token(
            token_hash=digest, token_kind=_KIND_ACCESS, now_ts=self._now_ts()
        )
        return None if verified is None else self.store.get_client(verified[0])

    def unauthorized_headers(self, request: Request) -> dict[str, str]:
        issuer = self._resolve_issuer(request)
        return {
            "WWW-Authenticate": (f'Bearer resource_metadata="{issuer}{OAUTH_RESOURCE}"'),
            "Cache-Control": "no-store",
        }

    def _issue_token_pair(self, client_id: str, scope: str) -> dict[str, object]:
        now_ts = self._now_ts()
        now_iso = self._now_iso()
        access_token = self.config.mint_secret()
        refresh_token = self.config.mint_secret()
        self.store.store_token(
            token_hash=_sha256_hex(access_token),
            token_kind=_KIND_ACCESS,
            client_id=client_id,
            scope=scope,
            expires_at=now_ts + _ACCESS_TTL_S,
            now=now_iso,
        )
        self.store.store_token(
            token_hash=_sha256_hex(refresh_token),
            token_kind=_KIND_REFRESH,
            client_id=client_id,
            scope=scope,
            expires_at=now_ts + _REFRESH_TTL_S,
            now=now_iso,
        )
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expires_in": int(_ACCESS_TTL_S),
            "scope": scope,
        }

    def _exchange_authorization_code(
        self, params: dict[str, str], client_id: str, headers: dict[str, str]
    ) -> JSONResponse:
        code = params.get("code", "")
        redirect_uri = params.get("redirect_uri", "")
        code_verifier = params.get("code_verifier", "")
        if not code or not redirect_uri or not code_verifier:
            _log.warning(
                "External MCP OAuth exchange rejected (invalid_request, authorization_code) for client %s",
                _quoted(client_id),
            )
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        consumed = self.store.consume_auth_code(
            code_hash=_sha256_hex(code),
            client_id=client_id,
            redirect_uri=redirect_uri,
            now_ts=self._now_ts(),
        )
        if consumed is None:
            _log.warning(
                "External MCP OAuth exchange rejected (invalid_grant) for client %s redirect_uri %s",
                _quoted(client_id),
                _quoted(redirect_uri),
            )
            return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=headers)
        challenge, method, scope = consumed
        if (
            method != "S256"
            or not (code_verifier.isascii() and challenge.isascii())
            or not hmac.compare_digest(_pkce_s256(code_verifier), challenge)
        ):
            _log.warning(
                "External MCP OAuth exchange rejected (pkce_mismatch) for client %s",
                _quoted(client_id),
            )
            return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=headers)
        _log.info(
            "External MCP OAuth grant issued (authorization_code) for client %s scope %s",
            client_id,
            scope,
        )
        return JSONResponse(self._issue_token_pair(client_id, scope), headers=headers)

    def _exchange_refresh_token(
        self, params: dict[str, str], client_id: str, headers: dict[str, str]
    ) -> JSONResponse:
        refresh_token = params.get("refresh_token", "")
        if not refresh_token:
            _log.warning(
                "External MCP OAuth exchange rejected (invalid_request, refresh_token) for client %s",
                _quoted(client_id),
            )
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        refresh_hash = _sha256_hex(refresh_token)
        with self._redeeming:
            verified = self.store.verify_token(
                token_hash=refresh_hash, token_kind=_KIND_REFRESH, now_ts=self._now_ts()
            )
            if verified is None:
                _log.warning(
                    "External MCP OAuth exchange rejected (invalid_refresh_grant) for client %s",
                    _quoted(client_id),
                )
                return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=headers)
            token_client_id, scope = verified
            if client_id and client_id != token_client_id:
                _log.warning(
                    "External MCP OAuth exchange rejected (client_mismatch) for client %s expected %s",
                    _quoted(client_id),
                    token_client_id,
                )
                return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=headers)
            self.store.revoke_token(token_hash=refresh_hash)
        _log.info(
            "External MCP OAuth grant issued (refresh_token) for client %s scope %s",
            token_client_id,
            scope,
        )
        return JSONResponse(self._issue_token_pair(token_client_id, scope), headers=headers)

    async def _exchange_token_request(self, request: Request) -> JSONResponse:
        headers = _oauth_cors_headers(no_store=True)
        params = await _read_token_params(request)
        if params is None:
            _log.warning("External MCP OAuth exchange rejected (malformed_body)")
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        grant_type = params.get("grant_type", "")
        client_id = params.get("client_id", "") or _basic_client_id(
            request.headers.get("authorization")
        )
        if grant_type == "authorization_code":
            return await asyncio.to_thread(
                self._exchange_authorization_code, params, client_id, headers
            )
        if grant_type == "refresh_token":
            return await asyncio.to_thread(self._exchange_refresh_token, params, client_id, headers)
        _log.warning(
            "External MCP OAuth exchange rejected (unsupported_grant_type=%s) for client %s",
            _quoted(grant_type),
            _quoted(client_id),
        )
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400, headers=headers)

    def _protected_resource_payload(self, request: Request) -> dict[str, object]:
        issuer = self._resolve_issuer(request)
        return {
            "resource": f"{issuer}{MCP}",
            "authorization_servers": [issuer],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [_SCOPE],
        }

    async def _assign_agent(
        self,
        client: OAuthClientInfo,
        agent_uuid: str,
        can_authorize_agent: Callable[[str], Awaitable[bool]],
    ) -> None:
        try:
            target = canonical_agent_uuid(agent_uuid or client.agent_uuid or "")
        except ValueError as exc:
            raise HTTPException(400, "Select a provisioned Cloud Personal Agent UUID") from exc
        if not await can_authorize_agent(target):
            raise HTTPException(403, "The Cloud Personal Agent is unavailable")
        if not await asyncio.to_thread(self.store.assign_client_agent, client.client_id, target):
            raise HTTPException(409, "OAuth client already has a different provisioned Agent")

    async def _register_client(self, request: Request) -> JSONResponse:
        # A page of another origin can send any other type without a preflight, which fails here.
        if not _is_json(request):
            raise HTTPException(422, "Client metadata must be application/json")
        try:
            body = _DynamicClientRequest.model_validate_json(await request.body())
        except ValidationError:
            return JSONResponse(
                {"error": "invalid_client_metadata"},
                status_code=400,
                headers=_oauth_cors_headers(),
            )
        validated_uris = tuple(_validate_redirect_uri(uri) for uri in body.redirect_uris)
        client_id = f"mcp-{self.config.mint_secret()[:16]}"
        client = await asyncio.to_thread(
            self.store.register_client,
            client_id,
            body.client_name,
            validated_uris,
            self._now_iso(),
        )
        if client is None:
            _log.warning("External MCP OAuth register refused: too many unapproved clients")
            raise HTTPException(503, "Too many OAuth clients are waiting for approval")
        _log.warning(
            "External MCP OAuth register: client_id=%s client_name=%s redirect_uris=%s",
            client.client_id,
            _quoted(client.client_name),
            list(client.redirect_uris),
        )
        return JSONResponse(
            {
                "client_id": client.client_id,
                "client_name": client.client_name,
                "redirect_uris": list(client.redirect_uris),
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
            status_code=201,
            headers=_oauth_cors_headers(),
        )

    def build_router(self, can_authorize_agent: Callable[[str], Awaitable[bool]]) -> APIRouter:
        router = APIRouter()

        @router.get(OAUTH_RESOURCE)
        async def protected_resource_metadata(request: Request) -> JSONResponse:
            return JSONResponse(
                self._protected_resource_payload(request), headers=_oauth_cors_headers()
            )

        @router.get(OAUTH_SCOPED_RESOURCE)
        async def protected_resource_metadata_scoped(
            request: Request, resource_path: str
        ) -> JSONResponse:
            if f"/{resource_path}" != MCP:
                raise HTTPException(404, "Unknown OAuth resource")
            return JSONResponse(
                self._protected_resource_payload(request), headers=_oauth_cors_headers()
            )

        @router.get(OAUTH_SERVER)
        async def auth_server_metadata(request: Request) -> JSONResponse:
            issuer = self._resolve_issuer(request)
            return JSONResponse(
                {
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}{OAUTH_AUTHORIZE}",
                    "token_endpoint": f"{issuer}{OAUTH_EXCHANGE}",
                    "registration_endpoint": f"{issuer}{OAUTH_REGISTER}",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "scopes_supported": [_SCOPE],
                },
                headers=_oauth_cors_headers(),
            )

        @router.get(OAUTH_AUTHORIZE)
        def authorize_page(
            client_id: str = Query(..., min_length=1),
            redirect_uri: str = Query(..., min_length=1),
            response_type: str = Query("code"),
            code_challenge: str = Query(..., min_length=16),
            code_challenge_method: str = Query("S256"),
            state: str = Query(""),
            resource: str = Query(""),
        ) -> Response:
            client = self.store.get_client(client_id)
            if client is None or redirect_uri not in client.redirect_uris:
                _log.warning(
                    "External MCP OAuth authorize GET rejected (unknown client or redirect) for client %s redirect_uri %s",
                    _quoted(client_id),
                    _quoted(redirect_uri),
                )
                raise HTTPException(400, "Unknown OAuth client or redirect_uri")
            if response_type != "code" or code_challenge_method != "S256":
                _log.warning(
                    "External MCP OAuth authorize GET rejected (unsupported pkce) for client %s response_type=%s method=%s",
                    client.client_id,
                    _quoted(response_type),
                    _quoted(code_challenge_method),
                )
                raise HTTPException(400, "Only response_type=code with PKCE S256 is supported")
            _log.warning(
                "External MCP OAuth authorize GET rendered consent page for client %s",
                client.client_id,
            )
            page = _render_consent_html(
                client_name=client.client_name,
                client_id=client.client_id,
                redirect_uri=redirect_uri,
                state=state,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                resource=resource,
            )
            return HTMLResponse(
                page,
                headers=_consent_headers(redirect_uri),
            )

        @router.post(OAUTH_AUTHORIZE)
        async def authorize_submit(
            client_id: str = Form(...),
            redirect_uri: str = Form(...),
            state: str = Form(""),
            code_challenge: str = Form(...),
            code_challenge_method: str = Form("S256"),
            resource: str = Form(""),
            gateway_token: str = Form(""),
            agent_uuid: str = Form(""),
            decision: str = Form("approve"),
        ) -> Response:
            client = await asyncio.to_thread(self.store.get_client, client_id)
            if client is None or redirect_uri not in client.redirect_uris:
                _log.warning(
                    "External MCP OAuth authorize POST rejected (unknown client or redirect) for client %s redirect_uri %s",
                    _quoted(client_id),
                    _quoted(redirect_uri),
                )
                raise HTTPException(400, "Unknown OAuth client or redirect_uri")
            if decision != "approve":
                _log.warning(
                    "External MCP OAuth authorize POST denied (%s) for client %s",
                    _quoted(decision),
                    client.client_id,
                )
                params = {"error": "access_denied"}
                if state:
                    params["state"] = state
                return RedirectResponse(_append_query(redirect_uri, params), status_code=302)
            if len(code_challenge) < 16 or code_challenge_method != "S256":
                _log.warning(
                    "External MCP OAuth authorize POST rejected (unsupported pkce) for client %s method=%s",
                    client.client_id,
                    _quoted(code_challenge_method),
                )
                raise HTTPException(400, "Only response_type=code with PKCE S256 is supported")
            if not hmac.compare_digest(
                _sha256_hex(gateway_token.strip()), self.config.gateway_token_digest
            ):
                _log.warning(
                    "External MCP OAuth authorize POST rejected (invalid gateway secret) for client %s",
                    client.client_id,
                )
                page = _render_consent_html(
                    client_name=client.client_name,
                    client_id=client.client_id,
                    redirect_uri=redirect_uri,
                    state=state,
                    code_challenge=code_challenge,
                    code_challenge_method=code_challenge_method,
                    resource=resource,
                    error_message="Invalid token",
                )
                return HTMLResponse(page, status_code=401, headers=_consent_headers(redirect_uri))
            if agent_uuid.strip() or client.agent_uuid is not None:
                await self._assign_agent(client, agent_uuid, can_authorize_agent)
            raw_code = self.config.mint_secret()
            await asyncio.to_thread(
                self.store.issue_auth_code,
                code_hash=_sha256_hex(raw_code),
                client_id=client.client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=_SCOPE,
                expires_at=self._now_ts() + _CODE_TTL_S,
            )
            _log.warning(
                "External MCP OAuth authorize POST issued authorization code for client %s",
                client.client_id,
            )
            params = {"code": raw_code}
            if state:
                params["state"] = state
            return RedirectResponse(_append_query(redirect_uri, params), status_code=302)

        _ = router.add_api_route(
            OAUTH_REGISTER, self._register_client, methods=["POST"], status_code=201
        )
        _ = router.add_api_route(OAUTH_EXCHANGE, self._exchange_token_request, methods=["POST"])
        return router
