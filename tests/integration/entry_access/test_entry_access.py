"""Who the two entries of a running Host let in, for every route it has.

The routes come from `BROWSER_ROUTES`, which `test_external_mcp_bridge.py` holds equal to what the
Host mounts. A new route is therefore checked here without being named, and has to require a login
unless it is added to one of the two lists below with a reason.
"""

import asyncio
import re
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_local_token
from meiva_meta_harness.browser_http.contracts import routes
from meiva_meta_harness.browser_http.contracts.routes import BROWSER_ROUTES, LOCAL_ONLY_ROUTES
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    lease_fixture_ports,
    serve_fixture,
    start_host,
)
from tests.integration.entry_access.web_fixture import serve_web

type Route = tuple[str, str]

# Open to anyone on both entries, whatever page asks.
_OPEN: dict[Route, str] = {
    ("GET", routes.HEALTHZ): "says that the Host is up and which commit it runs",
    ("OPTIONS", routes.MCP): "a preflight carries no credential; it names the allowed headers",
    ("GET", routes.OAUTH_RESOURCE): "tells an MCP client where to sign in",
    ("GET", routes.OAUTH_SCOPED_RESOURCE): "tells an MCP client where to sign in",
    ("GET", routes.OAUTH_SERVER): "tells an MCP client where to sign in",
    ("POST", routes.OAUTH_REGISTER): "a client registers before it can sign in; it gains no access",
    ("GET", routes.OAUTH_AUTHORIZE): "the page that asks for the Meiva token",
    ("POST", routes.OAUTH_AUTHORIZE): "checks the Meiva token in its form",
    ("POST", routes.OAUTH_EXCHANGE): "checks the code or refresh token in its form",
}
# Answer without a session, but only to a page of the entry itself.
_SIGN_IN: dict[Route, str] = {
    ("GET", routes.AUTH_CHECK): "tells the page whether it is signed in",
    ("POST", routes.AUTH_LOGOUT): "forgets the session it is given, if any",
}
_LOGIN: Route = ("POST", routes.AUTH_LOGIN)
_PAGES = ("/", "/login", "/icon.svg")

_PARAMS = {
    "agent": str(AGENT),
    "attachment": "00000000-0000-4000-9000-00000000f019",
    "turn_id": "turn-1",
    "kind": "to-user",
    "mode": "list",
    "resource_path": "mcp",
}
_MARK = "X-Meiva-Browser-Origin"
_PUBLIC = "public.example.test"
_PUBLIC_ORIGIN = f"https://{_PUBLIC}"
_OTHER = "https://other.example.test"
_REFUSED = frozenset({401, 403})
_API = tuple(route for route in BROWSER_ROUTES if route[1].startswith(f"{routes.API}/"))


def _path(template: str) -> str:
    return re.sub(r"\{(\w+)(?::path)?\}", lambda found: _PARAMS[found[1]], template)


def _page(origin: str) -> dict[str, str]:
    """What the web page served from `origin` sends."""
    return {_MARK: origin, "Origin": origin, "Sec-Fetch-Site": "same-origin"}


def _tunnel(headers: Mapping[str, str]) -> dict[str, str]:
    """`headers` as a tunnel for the public name passes them on."""
    return {**headers, "Host": _PUBLIC, "X-Forwarded-Proto": "https"}


@dataclass(frozen=True, slots=True)
class _Entries:
    home: Path
    local: httpx.AsyncClient
    public: httpx.AsyncClient

    @property
    def local_origin(self) -> str:
        return str(self.local.base_url).rstrip("/")

    def credential(self, path: str) -> dict[str, str]:
        """The token a program sends to `path`; a page of this computer sends none."""
        if path in LOCAL_ONLY_ROUTES and path != routes.BRIDGE_ADMIN_REVOKE:
            return _bearer(read_local_token(local_mcp_token_file(self.home), home=self.home))
        if path.startswith(f"{routes.API}/") and path != routes.AUTH_LOGIN:
            return {}
        return _bearer(HOST_TOKEN)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _client(port: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=30)


@asynccontextmanager
async def _host(
    home: Path, port: int, public_port: int, host_port: int, *options: str
) -> AsyncGenerator[_Entries]:
    home = home.resolve()
    start = partial(
        start_host,
        home,
        configure_node(home, host_port),
        browser_port=port,
        public=(public_port, _PUBLIC_ORIGIN),
        options=options,
    )
    async with (
        serve_fixture(home, "host.log", start),
        _client(port) as local,
        _client(public_port) as public,
    ):
        for entry in (local, public):
            _ = await get_when(entry, routes.HEALTHZ, lambda reply: reply.status_code == 200)
        yield _Entries(home, local, public)


async def _status(
    client: httpx.AsyncClient, method: str, path: str, headers: Mapping[str, str]
) -> int:
    # Only the head: a live stream has no end.
    async with client.stream(method, path, headers=headers) as reply:
        return reply.status_code


async def _statuses(
    client: httpx.AsyncClient, asked: Iterable[Route], headers: Mapping[str, str]
) -> dict[Route, int]:
    chosen = tuple(asked)
    replies = await asyncio.gather(
        *(_status(client, method, _path(path), headers) for method, path in chosen)
    )
    return dict(zip(chosen, replies, strict=True))


def _outside(statuses: Mapping[Route, int], allowed: frozenset[int]) -> dict[Route, int]:
    return {route: status for route, status in statuses.items() if status not in allowed}


def _not_served(statuses: Mapping[Route, int]) -> dict[Route, int]:
    """The routes that refused the caller or failed. A missing body or item is an answer."""
    return {r: status for r, status in statuses.items() if status in _REFUSED or status >= 500}


async def _handshakes(client: httpx.AsyncClient, headers: Mapping[str, str]) -> dict[str, int]:
    """The status that every path answers a WebSocket handshake with; 101 when it opens one."""

    async def shake(path: str) -> int:
        url = f"ws://127.0.0.1:{client.base_url.port}{_path(path)}"
        given = dict(headers)
        # The library writes `Host` from the URL, so another one needs the URL to name it.
        host = given.pop("Host", None)
        target = url if host is None else f"ws://{host}{_path(path)}"
        try:
            async with connect(
                target,
                host="127.0.0.1",
                port=client.base_url.port,
                additional_headers=given,
                proxy=None,
            ):
                return 101
        except InvalidStatus as refused:
            return refused.response.status_code

    paths = sorted({path for _, path in BROWSER_ROUTES})
    return dict(zip(paths, await asyncio.gather(*map(shake, paths)), strict=True))


async def _assert_foreign_requests_refused(entries: _Entries) -> None:
    everything = (*BROWSER_ROUTES, *(("GET", page) for page in _PAGES))
    here = httpx.URL(entries.local_origin).netloc.decode()
    page = _page(entries.local_origin)
    for addressed in ({"Host": _PUBLIC}, {"Host": here, "X-Forwarded-Host": _PUBLIC}):
        # The Meiva token does not help either.
        for sent in (page, _bearer(HOST_TOKEN)):
            statuses = await _statuses(entries.local, everything, {**sent, **addressed})
            assert _outside(statuses, frozenset({403})) == {}, (addressed, sent)
    guarded = [route for route in BROWSER_ROUTES if route not in _OPEN]
    for foreign in (
        {"Origin": _OTHER},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {**page, "Origin": _OTHER},
        {**page, "Sec-Fetch-Site": "cross-site"},
    ):
        statuses = await _statuses(entries.local, guarded, foreign)
        assert _outside(statuses, _REFUSED) == {}, foreign
    for foreign in ({"Host": _PUBLIC}, {"Origin": _OTHER}):
        assert set((await _handshakes(entries.local, foreign)).values()) == {403}, foreign


def test_every_open_route_is_still_a_route() -> None:
    assert {*_OPEN, *_SIGN_IN} <= {*BROWSER_ROUTES}


async def test_the_local_entry_serves_this_computer_and_nobody_else(tmp_path: Path) -> None:
    port, public_port, host_port = lease_fixture_ports(3)
    async with _host(tmp_path, port, public_port, host_port) as entries:
        page = _page(entries.local_origin)
        served = {
            (method, path): await _status(
                entries.local, method, _path(path), {**page, **entries.credential(path)}
            )
            for method, path in BROWSER_ROUTES
        }
        assert _not_served(served) == {}
        await _assert_foreign_requests_refused(entries)


async def _assert_local_only_routes_missing(entries: _Entries, page: Mapping[str, str]) -> None:
    """They are not mounted, so a holder of the token they take gets no other answer."""
    for method, path in BROWSER_ROUTES:
        if path in LOCAL_ONLY_ROUTES:
            held = {**page, **entries.credential(path)}
            assert await _status(entries.public, method, _path(path), held) == 404, path


async def test_the_public_entry_asks_everyone_to_sign_in(tmp_path: Path) -> None:
    port, public_port, host_port = lease_fixture_ports(3)
    async with _host(tmp_path, port, public_port, host_port) as entries:
        page = _tunnel(_page(_PUBLIC_ORIGIN))
        guarded = {*BROWSER_ROUTES} - {*_OPEN, *_SIGN_IN}
        statuses = await _statuses(entries.public, guarded, page)
        assert _outside(statuses, frozenset({401, 404})) == {}
        await _assert_local_only_routes_missing(entries, page)
        check = await entries.public.get(routes.AUTH_CHECK, headers=page)
        assert check.json() == {"authenticated": False}
        assert set((await _handshakes(entries.public, page)).values()) == {403}


async def test_the_public_entry_serves_who_signed_in(tmp_path: Path) -> None:
    port, public_port, host_port = lease_fixture_ports(3)
    async with _host(tmp_path, port, public_port, host_port) as entries:
        public, page = entries.public, _tunnel(_page(_PUBLIC_ORIGIN))
        token = {**page, **_bearer(HOST_TOKEN)}
        login = await public.post(routes.AUTH_LOGIN, headers=token)
        assert login.status_code == 200
        # The tunnel ends TLS in front, so the cookie is sent back by hand over this socket.
        signed_in = {**page, "Cookie": login.headers["set-cookie"].split(";", 1)[0]}
        behind = {*_API} - {_LOGIN, *_SIGN_IN}
        assert _not_served(await _statuses(public, behind, signed_in)) == {}
        mcp = {route for route in BROWSER_ROUTES if route[1] == routes.MCP}
        assert _not_served(await _statuses(public, mcp, token)) == {}
        assert (await public.post(routes.AUTH_LOGOUT, headers=signed_in)).status_code == 200
        statuses = await _statuses(public, behind, signed_in)
        assert _outside(statuses, frozenset({401})) == {}


async def test_the_web_server_opens_no_way_around_the_login(tmp_path: Path) -> None:
    port, public_port, host_port, web_port = lease_fixture_ports(4)
    # What the Host unit passes for the web server's own address.
    web_origin = f"http://127.0.0.1:{web_port}"
    option = ("--browser-origin", web_origin)
    async with (
        serve_web(port, web_port),
        _host(tmp_path, port, public_port, host_port, *option) as entries,
        _client(web_port) as web,
    ):
        _ = await get_when(web, "/login", lambda reply: reply.status_code == 200)
        pages = [("GET", page) for page in _PAGES]
        assert set((await _statuses(web, pages, {})).values()) == {200}
        # The web server is the only source of pages; the Host has none to give.
        assert set((await _statuses(entries.local, pages, {})).values()) == {404}
        assert set((await _statuses(entries.public, pages, _tunnel({}))).values()) == {404}
        await _assert_foreign_requests_refused(entries)

        # The web server sends every `/api` request on to the local entry.
        here = _page(web_origin)
        behind = [route for route in _API if route != _LOGIN]
        assert _not_served(await _statuses(web, behind, here)) == {}
        for sent in ({}, _page(_PUBLIC_ORIGIN), _page(web_origin)):
            statuses = await _statuses(web, _API, _tunnel(sent))
            assert _outside(statuses, _REFUSED) == {}, sent


async def test_another_page_cannot_register_an_oauth_client(tmp_path: Path) -> None:
    """A page may send these types to another origin without asking first; JSON needs a preflight."""
    port, public_port, host_port = lease_fixture_ports(3)
    body = b'{"client_name": "x", "redirect_uris": ["https://other.example.test/back"]}'
    foreign = {"Origin": _OTHER, "Sec-Fetch-Site": "cross-site"}
    async with _host(tmp_path, port, public_port, host_port) as entries:

        async def register(content_type: str | None) -> int:
            typed = {} if content_type is None else {"Content-Type": content_type}
            reply = await entries.local.post(
                routes.OAUTH_REGISTER, content=body, headers={**foreign, **typed}
            )
            return reply.status_code

        for simple in (
            None,
            "text/plain",
            "text/plain;charset=UTF-8",
            "application/x-www-form-urlencoded",
            "multipart/form-data; boundary=x",
        ):
            assert await register(simple) == 422, simple
        asked = {**foreign, "Access-Control-Request-Method": "POST"}
        preflight = await entries.local.options(routes.OAUTH_REGISTER, headers=asked)
        assert preflight.status_code == 405
        # The body itself is fine, so only its type was refused.
        assert await register("application/json") == 201


@pytest.mark.parametrize(
    ("same_port", "reason"),
    ((False, "Set `deploy.public_port` in host.json"), (True, "Public browser port must differ")),
)
async def test_the_host_does_not_start_with_an_unusable_public_entry(
    same_port: bool, reason: str, tmp_path: Path
) -> None:
    home = tmp_path.resolve()
    port, host_port = lease_fixture_ports(2)
    options = ("--browser-origin", _PUBLIC_ORIGIN)
    if same_port:
        options += ("--public-port", str(port))
    start = partial(
        start_host, home, configure_node(home, host_port), browser_port=port, options=options
    )
    async with serve_fixture(home, "host.log", start) as process:
        assert await asyncio.wait_for(process.wait(), 30) != 0
    assert reason in (home / "host.log").read_text(encoding="utf-8")
