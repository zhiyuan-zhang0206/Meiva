# meiva:link gateway/docs/entry-points.md

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from base.host.net.auth import verify_bearer_digest

_BROWSER_ORIGIN = "X-Meiva-Browser-Origin"
_COOKIE_PATH = "/api/node"
_TTL = 24 * 60 * 60
_CAPACITY = 512
_NO_CACHE = {"Cache-Control": "no-store"}
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class _BrowserOrigin:
    value: str
    cookie: str
    secure: bool

    @classmethod
    def parse(cls, value: str) -> "_BrowserOrigin":
        parsed = urlsplit(value)
        host = parsed.hostname
        if host is None or parsed.username is not None or parsed.password is not None:
            raise ValueError("Node browser origins require a hostname without user information")
        secure = parsed.scheme == "https"
        if not secure and (parsed.scheme != "http" or not _loopback(host)):
            raise ValueError("Node browser origins require HTTPS except for loopback")
        port = parsed.port
        host = f"[{host}]" if ":" in host else host
        default = 443 if secure else 80
        authority = host if port in (None, default) else f"{host}:{port}"
        if value != f"{parsed.scheme}://{authority}" or any(ch.isspace() for ch in value):
            raise ValueError("Node browser origins must be canonical origins without a path")
        digest = sha256(value.encode()).hexdigest()[:16]
        prefix = "__Secure-" if secure else ""
        return cls(value, f"{prefix}meiva-node-session-{digest}", secure)


def _unauthenticated() -> HTTPException:
    return HTTPException(
        401,
        "Node gateway authentication required",
        headers={**_NO_CACHE, "WWW-Authenticate": "Bearer"},
    )


@dataclass(slots=True)
class NodeSessions:
    bearer_digest: str
    browser_origins: Iterable[str]
    now: Callable[[], float]
    mint: Callable[[], str]
    _origins: dict[str, _BrowserOrigin] = field(init=False)
    _sessions: dict[tuple[str, bytes], float] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._origins = {value: _BrowserOrigin.parse(value) for value in self.browser_origins}

    def _browser(self, request: Request) -> _BrowserOrigin:
        selected = request.headers.getlist(_BROWSER_ORIGIN)
        scope = self._origins.get(selected[0]) if len(selected) == 1 else None
        if scope is None or request.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            raise HTTPException(403, "Node browser origin is not allowed", headers=_NO_CACHE)
        presented = request.headers.getlist("Origin")
        if (presented or request.method not in _SAFE_METHODS) and presented != [scope.value]:
            raise HTTPException(403, "Node browser origin is not allowed", headers=_NO_CACHE)
        return scope

    def _key(self, request: Request, scope: _BrowserOrigin) -> tuple[str, bytes] | None:
        value = request.cookies.get(scope.cookie)
        if value is None or len(value) != 43 or not value.isascii():
            return None
        return scope.value, sha256(value.encode()).digest()

    def _is_valid(self, request: Request, scope: _BrowserOrigin) -> bool:
        key = self._key(request, scope)
        if key is None:
            return False
        deadline = self._sessions.get(key)
        if deadline is None:
            return False
        if deadline <= self.now():
            del self._sessions[key]
            return False
        return True

    def authorized(self, request: Request) -> bool:
        bearer = request.headers.getlist("Authorization")
        if bearer:
            return len(bearer) == 1 and verify_bearer_digest(bearer[0], (self.bearer_digest,))
        if _BROWSER_ORIGIN not in request.headers:
            return False
        return self._is_valid(request, self._browser(request))

    async def authenticate(self, request: Request) -> None:
        if not self.authorized(request):
            raise _unauthenticated()

    def _revoke(self, request: Request, scope: _BrowserOrigin) -> None:
        key = self._key(request, scope)
        if key is not None:
            _ = self._sessions.pop(key, None)

    def _open(self, request: Request, scope: _BrowserOrigin) -> JSONResponse:
        bearer = request.headers.getlist("Authorization")
        if len(bearer) != 1 or not verify_bearer_digest(bearer[0], (self.bearer_digest,)):
            raise _unauthenticated()
        self._revoke(request, scope)
        now = self.now()
        self._sessions = {key: expires for key, expires in self._sessions.items() if expires > now}
        if len(self._sessions) >= _CAPACITY:
            raise HTTPException(503, "Node browser session capacity reached", headers=_NO_CACHE)
        token = self.mint()
        self._sessions[scope.value, sha256(token.encode()).digest()] = now + _TTL
        reply = JSONResponse({"ok": True}, headers=_NO_CACHE)
        reply.set_cookie(
            scope.cookie,
            token,
            max_age=_TTL,
            path=_COOKIE_PATH,
            secure=scope.secure,
            httponly=True,
            samesite="strict",
        )
        return reply

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/api/node/auth")

        @router.post("/login")
        async def login(request: Request) -> JSONResponse:
            return self._open(request, self._browser(request))

        @router.get("/check")
        async def check(request: Request) -> JSONResponse:
            return JSONResponse(
                {"authenticated": self._is_valid(request, self._browser(request))},
                headers=_NO_CACHE,
            )

        @router.post("/logout")
        async def logout(request: Request) -> JSONResponse:
            scope = self._browser(request)
            self._revoke(request, scope)
            reply = JSONResponse({"ok": True}, headers=_NO_CACHE)
            reply.delete_cookie(
                scope.cookie,
                path=_COOKIE_PATH,
                secure=scope.secure,
                httponly=True,
                samesite="strict",
            )
            return reply

        return router
