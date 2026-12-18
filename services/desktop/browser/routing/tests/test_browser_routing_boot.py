import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from base.api_contracts.contracts import MACHINE_ENDPOINTS_PATH
from base.clock.tests.fakes import system_clock
from base.host.net.tests.local_http import serve_asgi
from base.host.system.tests.fake_commands import fake_host
from services.desktop.browser.routing.boot import browser_routes
from services.desktop.browser.routing.session import BrowserRoutes

_BEARER = "Bearer fixture-runner-token"


@contextmanager
def _runner(
    home: Path, *, directory: object, status: int = 200, raw: bytes | None = None
) -> Generator[BrowserRoutes]:
    async def endpoints(request: Request) -> Response:
        assert request.headers["authorization"] == _BEARER
        if status == 504:
            await asyncio.sleep(5.2)
        if raw is not None:
            return Response(raw)
        return JSONResponse(directory, status_code=status)

    app = Starlette(routes=[Route(MACHINE_ENDPOINTS_PATH, endpoints)])
    with serve_asgi(app) as gateway:
        env = {
            "MEIVA_HOME": str(home),
            "MEIVA_PROCESS_PROFILE": "runner",
            "MEIVA_GATEWAY_URL": gateway,
            "MEIVA_API_TOKEN": "fixture-runner-token",
        }
        yield browser_routes(
            env, home=home, machine_name="main-mini", timers=system_clock(), host=fake_host()
        )


@pytest.mark.parametrize(
    ("status", "raw", "error", "match"),
    [
        (401, None, RuntimeError, "directory returned HTTP 401"),
        (503, None, RuntimeError, "directory returned HTTP 503"),
        (504, None, RuntimeError, "directory request failed \\(ReadTimeout\\)"),
        (200, b"", ValueError, "directory returned an invalid response"),
        (200, b"{bad json", ValueError, "directory returned an invalid response"),
    ],
)
def test_peer_directory_reports_remote_failures(
    tmp_path: Path, status: int, raw: bytes | None, error: type[Exception], match: str
) -> None:
    with (
        _runner(tmp_path, directory={}, status=status, raw=raw) as routes,
        pytest.raises(error, match=match),
    ):
        _ = routes.peers()


@pytest.mark.parametrize(("name", "local"), [("main-mini", "main-mini"), (" ", None), (None, None)])
def test_the_launcher_names_the_local_machine(
    tmp_path: Path, name: str | None, local: str | None
) -> None:
    routes = browser_routes(
        {}, home=tmp_path, machine_name=name, timers=system_clock(), host=fake_host()
    )
    assert routes.local_machine == local
