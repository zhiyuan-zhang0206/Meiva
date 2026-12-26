"""Who a running Host lets in, for every route it has and every way a request can come.

The routes come from `BROWSER_ROUTES`, which `test_external_mcp_bridge.py` holds equal to what the
Host mounts, and what each name opens equal to what the mounts declare. A new route is therefore
checked here without being named: no public name reaches it unless it is under `/api` or part of
external MCP, and then it has to require a login unless it is added to one of the two lists below
with a reason.
"""

import asyncio
import re
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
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

# Open to anyone who reaches a name that has it, whatever page asks.
_OPEN: dict[Route, str] = {
    ("GET", routes.HEALTHZ): "says that the Host is up and which commit it runs; local only",
    ("OPTIONS", routes.MCP): "a preflight carries no credential; it names the allowed headers",
    ("GET", routes.OAUTH_RESOURCE): "tells an MCP client where to sign in",
    ("GET", routes.OAUTH_SCOPED_RESOURCE): "tells an MCP client where to sign in",
    ("GET", routes.OAUTH_SERVER): "tells an MCP client where to sign in",
    ("POST", routes.OAUTH_REGISTER): "a client registers before it can sign in; it gains no access",
    ("GET", routes.OAUTH_AUTHORIZE): "the page that asks for the Meiva token",
    ("POST", routes.OAUTH_AUTHORIZE): "checks the Meiva token in its form",
    ("POST", routes.OAUTH_EXCHANGE): "checks the code or refresh token in its form",
}
# Answer without a session, but only to the web page itself.
_SIGN_IN: dict[Route, str] = {
    ("GET", routes.AUTH_CHECK): "tells the page whether it is signed in",
    ("POST", routes.AUTH_LOGOUT): "forgets the session it is given, if any",
}
_PREVIEW: Route = ("GET", routes.PREVIEW_FILE)
_LOGIN: Route = ("POST", routes.AUTH_LOGIN)
_PAGES = ("/", "/login", "/icon.svg")

_PARAMS = {
    "agent": str(AGENT),
    "attachment": "00000000-0000-4000-9000-00000000f019",
    "turn_id": "turn-1",
    "kind": "to-user",
    "mode": "list",
    "resource_path": "mcp",
    "token": "invalid",
    "rel_path": "index.html",
}
_MARK = "X-Meiva-Browser-Origin"
_PUBLIC = "public.example.test"
_PUBLIC_ORIGIN = f"https://{_PUBLIC}"
_MCP = "mcp.example.test"
_OTHER = "https://other.example.test"
_NOBODY = "other.example.test"
_REFUSED = frozenset({401, 403})
# What each public name opens.
_API = tuple(route for route in BROWSER_ROUTES if route[1].startswith(f"{routes.API}/"))
_EXTERNAL_MCP = tuple(
    route
    for route in BROWSER_ROUTES
    if route[1] == routes.MCP or route[1].startswith(("/oauth/", "/.well-known/"))
)


def _path(template: str) -> str:
    return re.sub(r"\{(\w+)(?::path)?\}", lambda found: _PARAMS[found[1]], template)


def _page(origin: str) -> dict[str, str]:
    """What the web page served from `origin` sends."""
    return {_MARK: origin, "Origin": origin, "Sec-Fetch-Site": "same-origin"}


def _tunnel(headers: Mapping[str, str], name: str = _PUBLIC) -> dict[str, str]:
    """`headers` as a tunnel for a public name passes them on."""
    return {**headers, "Host": name, "X-Forwarded-Proto": "https"}


@dataclass(frozen=True, slots=True)
class _Host:
    home: Path
    client: httpx.AsyncClient

    @property
    def local_origin(self) -> str:
        return str(self.client.base_url).rstrip("/")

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
async def _running(home: Path, port: int, host_port: int, *options: str) -> AsyncGenerator[_Host]:
    home = home.resolve()
    names = ("--browser-origin", _PUBLIC_ORIGIN, "--external-mcp-issuer-url", f"https://{_MCP}")
    start = partial(
        start_host,
        home,
        configure_node(home, host_port),
        browser_port=port,
        options=(*names, *options),
    )
    async with serve_fixture(home, "host.log", start), _client(port) as client:
        _ = await get_when(client, routes.HEALTHZ, lambda reply: reply.status_code == 200)
        yield _Host(home, client)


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


async def _assert_foreign_requests_refused(host: _Host) -> None:
    everything = (*BROWSER_ROUTES, *(("GET", page) for page in _PAGES))
    here = httpx.URL(host.local_origin).netloc.decode()
    page = _page(host.local_origin)
    for addressed in (
        {"Host": _NOBODY},
        {"Host": here, "X-Forwarded-Host": _NOBODY},
        {"Host": here, "X-Forwarded-Host": ""},
        {"Host": here, "X-Forwarded-Host": f"{here}, {_PUBLIC}"},
        {"Host": "localhost:1"},
    ):
        # The Meiva token does not help either.
        for sent in (page, _bearer(HOST_TOKEN)):
            statuses = await _statuses(host.client, everything, {**sent, **addressed})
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
        statuses = await _statuses(host.client, guarded, foreign)
        assert _outside(statuses, _REFUSED) == {}, foreign
    for foreign in ({"Host": _NOBODY}, {"Origin": _OTHER}):
        assert set((await _handshakes(host.client, foreign)).values()) == {403}, foreign


def test_every_open_route_is_still_a_route() -> None:
    assert {*_OPEN, *_SIGN_IN} <= {*BROWSER_ROUTES}


async def test_this_computer_is_served_and_nobody_elses_page(tmp_path: Path) -> None:
    port, host_port = lease_fixture_ports(2)
    async with _running(tmp_path, port, host_port) as host:
        page = _page(host.local_origin)
        served = {
            (method, path): await _status(
                host.client, method, _path(path), {**page, **host.credential(path)}
            )
            for method, path in BROWSER_ROUTES
        }
        assert served.pop(_PREVIEW) == 403
        assert _not_served(served) == {}
        await _assert_foreign_requests_refused(host)


async def _assert_closed(
    host: _Host, opened: tuple[Route, ...], headers: Mapping[str, str]
) -> None:
    """Every other route is not there, so no token gets another answer from it."""
    for method, path in BROWSER_ROUTES:
        if (method, path) not in opened:
            held = {**headers, **host.credential(path)}
            assert await _status(host.client, method, _path(path), held) == 404, (method, path)


async def test_the_public_name_asks_everyone_to_sign_in(tmp_path: Path) -> None:
    port, host_port = lease_fixture_ports(2)
    async with _running(tmp_path, port, host_port) as host:
        page = _tunnel(_page(_PUBLIC_ORIGIN))
        statuses = await _statuses(host.client, {*_API} - {*_SIGN_IN}, page)
        assert statuses.pop(_PREVIEW) == 403
        assert _outside(statuses, frozenset({401})) == {}
        assert statuses["GET", routes.AGENTS] == 401
        await _assert_closed(host, _API, page)
        for path in (routes.MCP_LOCAL, routes.BRIDGE_PULL):
            assert await _status(host.client, "POST", path, page) == 404
        check = await host.client.get(routes.AUTH_CHECK, headers=page)
        assert check.json() == {"authenticated": False}
        assert set((await _handshakes(host.client, page)).values()) == {403}


async def test_the_mcp_name_opens_external_mcp_only(tmp_path: Path) -> None:
    port, host_port = lease_fixture_ports(2)
    async with _running(tmp_path, port, host_port) as host:
        asked = _tunnel({}, _MCP)
        # A client that reaches the Host directly cannot claim the web page's name.
        for sent in (asked, {**asked, "X-Forwarded-Host": _PUBLIC}):
            await _assert_closed(host, _EXTERNAL_MCP, sent)
        for path in (routes.MCP_LOCAL, routes.BRIDGE_PULL):
            assert await _status(host.client, "POST", path, asked) == 404
        assert await _status(host.client, "GET", routes.AGENTS, asked) == 404
        for method in ("GET", "POST", "DELETE"):
            assert await _status(host.client, method, routes.MCP, asked) == 401, method
        mcp = {route for route in _EXTERNAL_MCP if route[1] == routes.MCP}
        signed = {**asked, **_bearer(HOST_TOKEN)}
        assert _not_served(await _statuses(host.client, mcp, signed)) == {}
        assert set((await _handshakes(host.client, asked)).values()) == {403}


async def test_the_public_name_serves_who_signed_in(tmp_path: Path) -> None:
    port, host_port = lease_fixture_ports(2)
    async with _running(tmp_path, port, host_port) as host:
        client, page = host.client, _tunnel(_page(_PUBLIC_ORIGIN))
        login = await client.post(routes.AUTH_LOGIN, headers={**page, **_bearer(HOST_TOKEN)})
        assert login.status_code == 200
        # The tunnel ends TLS in front, so the cookie is sent back by hand over this socket.
        signed_in = {**page, "Cookie": login.headers["set-cookie"].split(";", 1)[0]}
        behind = {*_API} - {_LOGIN, *_SIGN_IN}
        served = await _statuses(client, behind, signed_in)
        assert served.pop(_PREVIEW) == 403
        assert _not_served(served) == {}
        assert (await client.post(routes.AUTH_LOGOUT, headers=signed_in)).status_code == 200
        statuses = await _statuses(client, behind, signed_in)
        assert statuses.pop(_PREVIEW) == 403
        assert _outside(statuses, frozenset({401})) == {}


async def _assert_forged_name_replaced(web: httpx.AsyncClient, web_port: int) -> None:
    """A public client of the web server cannot pass itself off as this computer."""
    web_origin = f"http://127.0.0.1:{web_port}"
    forged = {"X-Forwarded-Host": f"127.0.0.1:{web_port}"}
    # With what the sign-in routes answer: a local mark there is refused, the public page is not signed in.
    for sent, sign_in in (
        (forged, 403),
        ({**forged, **_page(web_origin)}, 403),
        ({**forged, **_tunnel(_page(_PUBLIC_ORIGIN))}, 200),
    ):
        statuses = await _statuses(web, {*_API} - {*_SIGN_IN}, _tunnel(sent))
        assert _outside(statuses, _REFUSED) == {}, sent
        check = await web.get(routes.AUTH_CHECK, headers=_tunnel(sent))
        logout = await web.post(routes.AUTH_LOGOUT, headers=_tunnel(sent))
        assert (check.status_code, logout.status_code) == (sign_in, sign_in), sent
        assert sign_in != 200 or check.json() == {"authenticated": False}, sent


async def test_through_the_web_server(tmp_path: Path) -> None:
    """The web page on this computer and at the public name, as each really arrives."""
    port, host_port, web_port = lease_fixture_ports(3)
    # What the Host unit passes for the web server's own address.
    web_origin = f"http://127.0.0.1:{web_port}"
    async with (
        serve_web(port, web_port),
        _running(tmp_path, port, host_port, "--browser-origin", web_origin) as host,
        _client(web_port) as web,
    ):
        _ = await get_when(web, "/login", lambda reply: reply.status_code == 200)
        pages = [("GET", page) for page in _PAGES]
        assert set((await _statuses(web, pages, {})).values()) == {200}
        # The web server is the only source of pages; the Host has none to give.
        assert set((await _statuses(host.client, pages, {})).values()) == {404}

        # On this computer, no login.
        behind = [route for route in _API if route != _LOGIN]
        served = await _statuses(web, behind, _page(web_origin))
        assert served.pop(_PREVIEW) == 403
        assert _not_served(served) == {}

        # The web server passes on the name the browser used, so the public one signs in.
        public = _tunnel(_page(_PUBLIC_ORIGIN))
        assert await _status(web, "GET", routes.AGENTS, public) == 401
        await _assert_forged_name_replaced(web, web_port)
        login = await web.post(routes.AUTH_LOGIN, headers={**public, **_bearer(HOST_TOKEN)})
        assert login.status_code == 200
        signed_in = {**public, "Cookie": login.headers["set-cookie"].split(";", 1)[0]}
        assert _not_served(await _statuses(web, [("GET", routes.AGENTS)], signed_in)) == {}
        # Another site's page cannot use the browser of this computer to act here.
        for foreign in ({"Origin": _OTHER}, {"Sec-Fetch-Site": "cross-site"}):
            statuses = await _statuses(web, behind, {**_page(web_origin), **foreign})
            assert _outside(statuses, _REFUSED) == {}, foreign
        await _assert_unclear_names_refused(port, web_port)


async def _asked_as_written(port: int, *headers: str) -> int:
    """The status of an Agent list read whose header lines no HTTP client library would send."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = (f"GET {routes.AGENTS} HTTP/1.1", *headers, "Connection: close", "", "")
    writer.write("\r\n".join(lines).encode())
    head = await asyncio.wait_for(reader.readline(), 30)
    writer.close()
    return int(head.split()[1])


async def _assert_unclear_names_refused(api_port: int, web_port: int) -> None:
    """Directly and through the web server: a name that is not exactly one of ours opens nothing."""
    for port in (api_port, web_port):
        here = f"127.0.0.1:{port}"
        page = (f"{_MARK}: http://{here}", "Sec-Fetch-Site: same-origin")
        assert await _asked_as_written(port, f"Host: {here}", *page) == 200, port
        for name in (f"{_NOBODY}:{port}", "localhost:1", f"{here}, {_PUBLIC}", f"x@{here}", ""):
            assert await _asked_as_written(port, f"Host: {name}", *page) in (400, 403), (port, name)
    here = f"127.0.0.1:{api_port}"
    for twice in (
        (f"Host: {here}", f"Host: {_PUBLIC}"),
        (f"Host: {here}", f"X-Forwarded-Host: {here}", f"X-Forwarded-Host: {_PUBLIC}"),
        (f"Host: {here}", f"X-Forwarded-Host: {here}, {_PUBLIC}"),
    ):
        assert await _asked_as_written(api_port, *twice) in (400, 403), twice


async def test_another_page_cannot_register_an_oauth_client(tmp_path: Path) -> None:
    """A page may send these types to another origin without asking first; JSON needs a preflight."""
    port, host_port = lease_fixture_ports(2)
    body = b'{"client_name": "x", "redirect_uris": ["https://other.example.test/back"]}'
    foreign = {"Origin": _OTHER, "Sec-Fetch-Site": "cross-site"}
    async with _running(tmp_path, port, host_port) as host:

        async def register(content_type: str | None) -> int:
            typed = {} if content_type is None else {"Content-Type": content_type}
            reply = await host.client.post(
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
        preflight = await host.client.options(routes.OAUTH_REGISTER, headers=asked)
        assert preflight.status_code == 405
        # The body itself is fine, so only its type was refused.
        assert await register("application/json") == 201
