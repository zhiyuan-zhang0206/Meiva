from __future__ import annotations

import base64
import hashlib
import hmac
import html
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

_CODE_TTL_S: Final[float] = 300.0
_ACCESS_TTL_S: Final[float] = 3600.0
_REFRESH_TTL_S: Final[float] = 30 * 86400.0
_DEFAULT_SCOPE: Final[str] = "mcp:cluster"
_KIND_ACCESS: Final[str] = "access"
_KIND_REFRESH: Final[str] = "refresh"


@dataclass(frozen=True, slots=True)
class OAuthClientInfo:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]


class OAuthStoreProtocol(Protocol):
    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo: ...

    def get_client(self, client_id: str) -> OAuthClientInfo | None: ...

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
    client_name: str = Field(min_length=1, max_length=128)
    redirect_uris: list[str] = Field(min_length=1, max_length=16)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _validate_redirect_uri(uri: str) -> str:
    parsed = urlparse(uri.strip())
    host = (parsed.hostname or "").casefold()
    if parsed.scheme == "https" and bool(host):
        return uri.strip()
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return uri.strip()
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
    scope: str,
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
.actions{{display:flex;gap:10px;margin-top:20px}}
button{{flex:1;padding:10px 14px;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;border:0}}
.approve{{background:#0f172a;color:#fff}}
.deny{{background:#e2e8f0;color:#334155}}
.meta{{font-size:13px;color:#475569;margin-top:8px}}
</style>
</head>
<body>
<div class="card">
<h2>Meiva Agent Network</h2>
<p><strong>{html.escape(client_name)}</strong> requests trusted cluster identity and full agent orchestration access.</p>
<div class="meta">Scope: <code>{html.escape(scope)}</code></div>
<div class="meta">Redirect: <code>{html.escape(redirect_uri)}</code></div>
{err_html}
<form method="post" action="/oauth/authorize">
<input type="hidden" name="client_id" value="{html.escape(client_id)}" />
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}" />
<input type="hidden" name="scope" value="{html.escape(scope)}" />
<input type="hidden" name="state" value="{html.escape(state)}" />
<input type="hidden" name="code_challenge" value="{html.escape(code_challenge)}" />
<input type="hidden" name="code_challenge_method" value="{html.escape(code_challenge_method)}" />
<input type="hidden" name="resource" value="{html.escape(resource)}" />
<label for="token">Meiva Operator / Gateway Token</label>
<input id="token" name="gateway_token" type="password" autocomplete="current-password" required />
<div class="actions">
<button class="deny" type="submit" name="decision" value="deny" formnovalidate>Deny</button>
<button class="approve" type="submit" name="decision" value="approve">Approve Access</button>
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
        "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; form-action {form_action}",
    }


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

    def verify_bearer(self, authorization: str | None) -> str | None:
        if not authorization:
            return None
        scheme, _, token = authorization.partition(" ")
        if scheme.casefold() != "bearer" or not token:
            return None
        digest = _sha256_hex(token)
        if hmac.compare_digest(digest, self.config.gateway_token_digest):
            return "local-operator"
        verified = self.store.verify_token(
            token_hash=digest, token_kind=_KIND_ACCESS, now_ts=self._now_ts()
        )
        return None if verified is None else verified[0]

    def unauthorized_headers(self, request: Request) -> dict[str, str]:
        issuer = self._resolve_issuer(request)
        return {
            "WWW-Authenticate": (
                f'Bearer resource_metadata="{issuer}/.well-known/oauth-protected-resource"'
            ),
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

    async def _exchange_token_request(self, request: Request) -> JSONResponse:
        form = await request.form()
        grant_type = str(form.get("grant_type", ""))
        client_id = str(form.get("client_id", ""))
        _ = str(form.get("resource", ""))
        if grant_type == "authorization_code":
            code = str(form.get("code", ""))
            redirect_uri = str(form.get("redirect_uri", ""))
            code_verifier = str(form.get("code_verifier", ""))
            if not code or not redirect_uri or not code_verifier:
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            consumed = self.store.consume_auth_code(
                code_hash=_sha256_hex(code),
                client_id=client_id,
                redirect_uri=redirect_uri,
                now_ts=self._now_ts(),
            )
            if consumed is None:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            challenge, method, scope = consumed
            if method != "S256" or not hmac.compare_digest(_pkce_s256(code_verifier), challenge):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            return JSONResponse(self._issue_token_pair(client_id, scope))

        if grant_type == "refresh_token":
            refresh_token = str(form.get("refresh_token", ""))
            if not refresh_token:
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            refresh_hash = _sha256_hex(refresh_token)
            verified = self.store.verify_token(
                token_hash=refresh_hash, token_kind=_KIND_REFRESH, now_ts=self._now_ts()
            )
            if verified is None:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            token_client_id, scope = verified
            if client_id and client_id != token_client_id:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            self.store.revoke_token(token_hash=refresh_hash)
            return JSONResponse(self._issue_token_pair(token_client_id, scope))

        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    def _protected_resource_payload(self, request: Request) -> dict[str, object]:
        issuer = self._resolve_issuer(request)
        return {
            "resource": f"{issuer}/mcp",
            "authorization_servers": [issuer],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [_DEFAULT_SCOPE],
        }

    def build_router(self) -> APIRouter:
        router = APIRouter()

        @router.get("/.well-known/oauth-protected-resource")
        async def protected_resource_metadata(request: Request) -> JSONResponse:
            return JSONResponse(self._protected_resource_payload(request))

        @router.get("/.well-known/oauth-protected-resource/{resource_path:path}")
        async def protected_resource_metadata_scoped(
            request: Request, resource_path: str
        ) -> JSONResponse:
            del resource_path
            return JSONResponse(self._protected_resource_payload(request))

        @router.get("/.well-known/oauth-authorization-server")
        async def auth_server_metadata(request: Request) -> JSONResponse:
            issuer = self._resolve_issuer(request)
            return JSONResponse(
                {
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/oauth/authorize",
                    "token_endpoint": f"{issuer}/oauth/token",
                    "registration_endpoint": f"{issuer}/oauth/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "scopes_supported": [_DEFAULT_SCOPE],
                }
            )

        @router.post("/oauth/register", status_code=201)
        async def register_client(body: _DynamicClientRequest) -> JSONResponse:
            validated_uris = tuple(_validate_redirect_uri(uri) for uri in body.redirect_uris)
            client_id = f"mcp-{self.config.mint_secret()[:16]}"
            client = self.store.register_client(
                client_id, body.client_name.strip(), validated_uris, self._now_iso()
            )
            return JSONResponse(
                {
                    "client_id": client.client_id,
                    "client_name": client.client_name,
                    "redirect_uris": list(client.redirect_uris),
                    "token_endpoint_auth_method": "none",
                },
                status_code=201,
            )

        @router.get("/oauth/authorize")
        async def authorize_page(
            client_id: str = Query(..., min_length=1),
            redirect_uri: str = Query(..., min_length=1),
            response_type: str = Query("code"),
            code_challenge: str = Query(..., min_length=16),
            code_challenge_method: str = Query("S256"),
            scope: str = Query(_DEFAULT_SCOPE),
            state: str = Query(""),
            resource: str = Query(""),
        ) -> Response:
            client = self.store.get_client(client_id)
            if client is None or redirect_uri not in client.redirect_uris:
                raise HTTPException(400, "Unknown OAuth client or redirect_uri")
            if response_type != "code" or code_challenge_method != "S256":
                raise HTTPException(400, "Only response_type=code with PKCE S256 is supported")
            page = _render_consent_html(
                client_name=client.client_name,
                client_id=client.client_id,
                redirect_uri=redirect_uri,
                scope=scope or _DEFAULT_SCOPE,
                state=state,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                resource=resource,
            )
            return HTMLResponse(
                page,
                headers=_consent_headers(redirect_uri),
            )

        @router.post("/oauth/authorize")
        async def authorize_submit(
            client_id: str = Form(...),
            redirect_uri: str = Form(...),
            scope: str = Form(_DEFAULT_SCOPE),
            state: str = Form(""),
            code_challenge: str = Form(...),
            code_challenge_method: str = Form("S256"),
            resource: str = Form(""),
            gateway_token: str = Form(""),
            decision: str = Form("approve"),
        ) -> Response:
            client = self.store.get_client(client_id)
            if client is None or redirect_uri not in client.redirect_uris:
                raise HTTPException(400, "Unknown OAuth client or redirect_uri")
            if decision != "approve":
                params = {"error": "access_denied"}
                if state:
                    params["state"] = state
                return RedirectResponse(_append_query(redirect_uri, params), status_code=302)
            if not hmac.compare_digest(
                _sha256_hex(gateway_token.strip()), self.config.gateway_token_digest
            ):
                page = _render_consent_html(
                    client_name=client.client_name,
                    client_id=client.client_id,
                    redirect_uri=redirect_uri,
                    scope=scope or _DEFAULT_SCOPE,
                    state=state,
                    code_challenge=code_challenge,
                    code_challenge_method=code_challenge_method,
                    resource=resource,
                    error_message="Invalid gateway token",
                )
                return HTMLResponse(page, status_code=401, headers=_consent_headers(redirect_uri))
            raw_code = self.config.mint_secret()
            self.store.issue_auth_code(
                code_hash=_sha256_hex(raw_code),
                client_id=client.client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope or _DEFAULT_SCOPE,
                expires_at=self._now_ts() + _CODE_TTL_S,
            )
            params = {"code": raw_code}
            if state:
                params["state"] = state
            return RedirectResponse(_append_query(redirect_uri, params), status_code=302)

        _ = router.add_api_route("/oauth/token", self._exchange_token_request, methods=["POST"])
        return router
