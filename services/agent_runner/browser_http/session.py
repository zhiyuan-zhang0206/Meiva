import os
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from base.api_contracts.web.routes import AUTH_CHECK, AUTH_LOGIN, AUTH_LOGOUT
from base.db.sqlite.write import write_transaction
from base.host.net.auth import verify_bearer_digest

# Browser session and bearer admission is the user transport's principal gate: an
# authenticated user session reaches the host-local capability user bindings, while an
# unauthenticated caller and every agent or external MCP transport are refused.

_BROWSER_ORIGIN = "X-Meiva-Browser-Origin"
_COOKIE_PATH = "/api"
_LEGACY_COOKIE_PATH = "/api/node"
_TTL = 12 * 60 * 60
_IDLE_TTL = 2 * 60 * 60
_MAX_SESSIONS = 512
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


type _SessionKey = tuple[str, str]


@dataclass(slots=True)
class _MemorySessionStore:
    now: Callable[[], float]
    _sessions: dict[_SessionKey, tuple[float, float]] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock)

    def touch(self, key: _SessionKey, _bearer_digest: str) -> bool:
        with self._lock:
            now = self.now()
            expires, idle_expires = self._sessions.get(key, (now, now))
            if min(expires, idle_expires) <= now:
                _ = self._sessions.pop(key, None)
                return False
            self._sessions[key] = expires, min(expires, now + _IDLE_TTL)
            return True

    def revoke(self, key: _SessionKey) -> None:
        with self._lock:
            _ = self._sessions.pop(key, None)

    def issue(self, key: _SessionKey, previous: _SessionKey | None, _bearer_digest: str) -> bool:
        with self._lock:
            now = self.now()
            self._sessions = {
                key: expiry
                for key, expiry in self._sessions.items()
                if min(expiry) > now and key != previous
            }
            if len(self._sessions) >= _MAX_SESSIONS:
                return False
            self._sessions[key] = now + _TTL, now + _IDLE_TTL
            return True


class _SessionStore:
    def __init__(
        self, path: Path, monotonic: Callable[[], float], wall_clock: Callable[[], float]
    ) -> None:
        self._path = path
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._offset = wall_clock() - monotonic()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with write_transaction(self._path, darwin=False, timeout_s=3) as conn:
            _ = conn.execute("""
                CREATE TABLE IF NOT EXISTS browser_sessions (
                    browser_origin TEXT NOT NULL,
                    token_sha256 TEXT NOT NULL,
                    bearer_digest TEXT NOT NULL,
                    created_at_wall_s REAL NOT NULL,
                    expires_at_wall_s REAL NOT NULL,
                    idle_expires_at_wall_s REAL NOT NULL,
                    PRIMARY KEY (browser_origin, token_sha256)
                ) STRICT
                """)
            self._prune(conn, self._now())

    def _now(self) -> float:
        return max(self._offset + self._monotonic(), self._wall_clock())

    @staticmethod
    def _prune(conn: sqlite3.Connection, now: float) -> None:
        _ = conn.execute(
            """
            DELETE FROM browser_sessions
            WHERE expires_at_wall_s <= ? OR idle_expires_at_wall_s <= ?
            """,
            (now, now),
        )

    def touch(self, key: _SessionKey, bearer_digest: str) -> bool:
        with write_transaction(self._path, darwin=False, timeout_s=3) as conn:
            now = self._now()
            self._prune(conn, now)
            return (
                conn.execute(
                    """
                UPDATE browser_sessions
                SET idle_expires_at_wall_s = MAX(idle_expires_at_wall_s, MIN(expires_at_wall_s, ?))
                WHERE browser_origin = ? AND token_sha256 = ? AND bearer_digest = ?
                    AND created_at_wall_s <= ?
                """,
                    (now + _IDLE_TTL, *key, bearer_digest, now),
                ).rowcount
                == 1
            )

    def revoke(self, key: _SessionKey) -> None:
        with write_transaction(self._path, darwin=False, timeout_s=3) as conn:
            self._prune(conn, self._now())
            self._delete(conn, key)

    @staticmethod
    def _delete(conn: sqlite3.Connection, key: _SessionKey) -> None:
        _ = conn.execute(
            "DELETE FROM browser_sessions WHERE browser_origin = ? AND token_sha256 = ?", key
        )

    def issue(self, key: _SessionKey, previous: _SessionKey | None, bearer_digest: str) -> bool:
        with write_transaction(self._path, darwin=False, timeout_s=3) as conn:
            now = self._now()
            self._prune(conn, now)
            if previous is not None:
                self._delete(conn, previous)
            return (
                conn.execute(
                    """
                INSERT INTO browser_sessions (
                    browser_origin,
                    token_sha256,
                    bearer_digest,
                    created_at_wall_s,
                    expires_at_wall_s,
                    idle_expires_at_wall_s
                )
                SELECT ?, ?, ?, ?, ?, ?
                WHERE (SELECT COUNT(*) FROM browser_sessions) < ?
                """,
                    (*key, bearer_digest, now, now + _TTL, now + _IDLE_TTL, _MAX_SESSIONS),
                ).rowcount
                == 1
            )


@dataclass(slots=True)
class NodeSessions:
    bearer_digest: str
    browser_origins: Iterable[str]
    now: Callable[[], float]
    mint: Callable[[], str]
    session_db_path: Path | None = None
    wall_clock: Callable[[], float] | None = None
    _origins: dict[str, _BrowserOrigin] = field(init=False)
    _sessions: _MemorySessionStore | _SessionStore = field(init=False)

    def __post_init__(self) -> None:
        self._origins = {value: _BrowserOrigin.parse(value) for value in self.browser_origins}
        if self.session_db_path is None:
            self._sessions = _MemorySessionStore(self.now)
        elif self.wall_clock is None:
            raise ValueError("Persistent browser sessions require a wall clock")
        else:
            self._sessions = _SessionStore(self.session_db_path, self.now, self.wall_clock)

    def _browser(self, request: Request) -> _BrowserOrigin:
        selected = request.headers.getlist(_BROWSER_ORIGIN)
        scope = self._origins.get(selected[0]) if len(selected) == 1 else None
        if scope is None or request.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            raise HTTPException(403, "Node browser origin is not allowed", headers=_NO_CACHE)
        presented = request.headers.getlist("Origin")
        if (presented or request.method not in _SAFE_METHODS) and presented != [scope.value]:
            raise HTTPException(403, "Node browser origin is not allowed", headers=_NO_CACHE)
        return scope

    def _key(self, request: Request, scope: _BrowserOrigin) -> tuple[str, str] | None:
        value = request.cookies.get(scope.cookie)
        if value is None or len(value) != 43 or not value.isascii():
            return None
        return scope.value, sha256(value.encode()).hexdigest()

    def _is_valid(self, request: Request, scope: _BrowserOrigin) -> bool:
        key = self._key(request, scope)
        return key is not None and self._sessions.touch(key, self.bearer_digest)

    def authorized(self, request: Request) -> bool:
        bearer = request.headers.getlist("Authorization")
        if bearer:
            return len(bearer) == 1 and verify_bearer_digest(bearer[0], (self.bearer_digest,))
        if _BROWSER_ORIGIN not in request.headers:
            return False
        return self._is_valid(request, self._browser(request))

    def authenticate(self, request: Request) -> None:
        if not self.authorized(request):
            raise _unauthenticated()

    def _revoke(self, request: Request, scope: _BrowserOrigin) -> None:
        key = self._key(request, scope)
        if key is not None:
            self._sessions.revoke(key)

    def _open(self, request: Request, scope: _BrowserOrigin) -> JSONResponse:
        bearer = request.headers.getlist("Authorization")
        if len(bearer) != 1 or not verify_bearer_digest(bearer[0], (self.bearer_digest,)):
            raise _unauthenticated()
        token = self.mint()
        key = scope.value, sha256(token.encode()).hexdigest()
        if not self._sessions.issue(key, self._key(request, scope), self.bearer_digest):
            raise HTTPException(503, "Node browser session capacity reached", headers=_NO_CACHE)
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
        router = APIRouter()

        @router.post(AUTH_LOGIN)
        def login(request: Request) -> JSONResponse:
            return self._open(request, self._browser(request))

        @router.get(AUTH_CHECK)
        def check(request: Request) -> JSONResponse:
            return JSONResponse(
                {"authenticated": self._is_valid(request, self._browser(request))},
                headers=_NO_CACHE,
            )

        @router.post(AUTH_LOGOUT)
        def logout(request: Request) -> JSONResponse:
            scope = self._browser(request)
            self._revoke(request, scope)
            reply = JSONResponse({"ok": True}, headers=_NO_CACHE)
            for cookie_path in (_COOKIE_PATH, _LEGACY_COOKIE_PATH):
                reply.delete_cookie(
                    scope.cookie,
                    path=cookie_path,
                    secure=scope.secure,
                    httponly=True,
                    samesite="strict",
                )
            return reply

        return router
