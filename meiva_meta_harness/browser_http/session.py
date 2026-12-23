import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from base.host.net.auth import verify_bearer_digest
from meiva_meta_harness.browser_http.contracts.routes import AUTH_CHECK, AUTH_LOGIN, AUTH_LOGOUT
from meiva_meta_harness.browser_http.contracts.session import AuthAck, AuthCheck
from meiva_meta_harness.host.net.browser_origins import browser_origin_of, parse_node_browser_origin
from meiva_meta_harness.storage.schemas.browser_sessions import BROWSER_SESSIONS_DB

# Browser session and bearer admission is the user transport's principal gate: an
# authenticated user session reaches the host-local capability user bindings, while an
# unauthenticated caller and every agent or external MCP transport are refused.

_BROWSER_ORIGIN = "X-Meiva-Browser-Origin"
_COOKIE_PATH = "/api"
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
        parsed_value, secure = parse_node_browser_origin(value)
        digest = sha256(parsed_value.encode()).hexdigest()[:16]
        prefix = "__Secure-" if secure else ""
        return cls(parsed_value, f"{prefix}meiva-node-session-{digest}", secure)


def _unauthenticated() -> HTTPException:
    return HTTPException(
        401,
        "Host authentication required",
        headers={**_NO_CACHE, "WWW-Authenticate": "Bearer"},
    )


type _SessionKey = tuple[str, str]


class _SessionStore:
    def __init__(
        self, path: Path, monotonic: Callable[[], float], wall_clock: Callable[[], float]
    ) -> None:
        self._path = path
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._offset = wall_clock() - monotonic()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        BROWSER_SESSIONS_DB.ensure(path, darwin=False, timeout_s=3)
        with BROWSER_SESSIONS_DB.write(self._path, darwin=False, timeout_s=3) as conn:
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
        with BROWSER_SESSIONS_DB.write(self._path, darwin=False, timeout_s=3) as conn:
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
        with BROWSER_SESSIONS_DB.write(self._path, darwin=False, timeout_s=3) as conn:
            self._prune(conn, self._now())
            self._delete(conn, key)

    @staticmethod
    def _delete(conn: sqlite3.Connection, key: _SessionKey) -> None:
        _ = conn.execute(
            "DELETE FROM browser_sessions WHERE browser_origin = ? AND token_sha256 = ?", key
        )

    def issue(self, key: _SessionKey, previous: _SessionKey | None, bearer_digest: str) -> bool:
        with BROWSER_SESSIONS_DB.write(self._path, darwin=False, timeout_s=3) as conn:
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
    session_db_path: Path
    wall_clock: Callable[[], float]
    _origins: dict[str, _BrowserOrigin] = field(init=False)
    _sessions: _SessionStore = field(init=False)

    def __post_init__(self) -> None:
        self._origins = {value: _BrowserOrigin.parse(value) for value in self.browser_origins}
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

    # meiva:note
    # A `<video>`, `<img>` or download link cannot send a header of ours, so a file's bytes are
    # admitted by the session cookie alone. The cookie is `SameSite=Strict`, and a browser that
    # says the request comes from another origin, same site included, is refused. Saying nothing is
    # allowed: WebKit sends neither `Origin` nor `Sec-Fetch-Site` for a download link.
    # Cookies ignore the port, so only the session of the address the request was sent to counts.
    def authenticate_media(self, request: Request) -> None:
        if "Authorization" in request.headers or _BROWSER_ORIGIN in request.headers:
            self.authenticate(request)
            return
        if request.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin"):
            raise HTTPException(403, "Node browser origin is not allowed", headers=_NO_CACHE)
        scope = self._addressed(request)
        if (
            scope is None
            or request.headers.getlist("Origin") not in ([], [scope.value])
            or not self._is_valid(request, scope)
        ):
            raise _unauthenticated()

    # meiva:note
    # The origin the browser sent the request to. The web server's rewrite and a TLS front replace
    # `Host` or the scheme and pass on the original as `X-Forwarded-*`. A page of another origin
    # cannot forge these: a media element or link sets no headers, and `fetch` needs a preflight.
    def _addressed(self, request: Request) -> _BrowserOrigin | None:
        scheme = request.headers.get("X-Forwarded-Proto") or request.url.scheme
        host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host", "")
        return self._origins.get(browser_origin_of(f"{scheme}://{host}") or "")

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
        reply = JSONResponse(AuthAck(ok=True).model_dump(mode="json"), headers=_NO_CACHE)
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

        @router.post(AUTH_LOGIN, response_model=AuthAck)
        def login(request: Request) -> JSONResponse:
            return self._open(request, self._browser(request))

        @router.get(AUTH_CHECK, response_model=AuthCheck)
        def check(request: Request) -> JSONResponse:
            return JSONResponse(
                AuthCheck(authenticated=self._is_valid(request, self._browser(request))).model_dump(
                    mode="json"
                ),
                headers=_NO_CACHE,
            )

        @router.post(AUTH_LOGOUT, response_model=AuthAck)
        def logout(request: Request) -> JSONResponse:
            scope = self._browser(request)
            self._revoke(request, scope)
            reply = JSONResponse(AuthAck(ok=True).model_dump(mode="json"), headers=_NO_CACHE)
            reply.delete_cookie(
                scope.cookie,
                path=_COOKIE_PATH,
                secure=scope.secure,
                httponly=True,
                samesite="strict",
            )
            return reply

        return router
