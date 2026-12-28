"""A page in an opaque frame has its bearer URL and no browser session."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from random import SystemRandom
from urllib.parse import quote
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.net.auth import new_session_id
from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.html_bridge import HTML_BRIDGE
from meiva_meta_harness.browser_http.server import local_route_caller
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web
from meiva_meta_harness.domain.to_user.file_hold import FileHold
from meiva_meta_harness.domain.to_user.file_stream import FileStream, file_stream, fixed_stream
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery, open_host_file

_ORIGIN = "https://web.example.test"
_AUTH = {"Authorization": "Bearer fixture"}
_ISSUE = "/api/agents/42/files/preview-token"
_MEDIA = "/api/agents/42/files/media"
_GRANT = TypeAdapter(dict[str, str])
_PAGE = b"<!doctype html><h1>Preview</h1>"


def _browser(home: Path, now: list[float]) -> httpx.AsyncClient:
    workspace = home / "workspace"
    policy = LinkedFilePolicy(user_home=home)

    @asynccontextmanager
    async def opened(
        agent: UUID | int, query: FileMediaQuery, host: str | None
    ) -> AsyncGenerator[FileStream]:
        assert agent == 42
        if query.source_item_id:
            assert host == "remote" and query.via == ["site/notes.md"]
        with FileHold() as hold:
            try:
                found = open_host_file(workspace, query, hold, policy=policy)
            except PermissionError:
                yield fixed_stream(403, b"", "application/json")
            except (OSError, ValueError):
                yield fixed_stream(404, b"", "application/json")
            else:
                stream = file_stream(found, query)
                if query.site_root:
                    # A peer returning internal metadata with bytes must not leak it.
                    headers = {
                        **stream.headers,
                        "X-Meiva-Site-Entry": "internal",
                        "X-Meiva-Site-Root": "internal",
                    }
                    stream = replace(stream, headers=headers)
                yield stream

    app = build_browser_fastapi_app(
        local_route_caller({}),
        gateway_token_digest=sha256(b"fixture").hexdigest(),
        browser_origins=(_ORIGIN,),
        monotonic=lambda: now[0],
        wall_clock=lambda: now[0],
        mint_session=lambda: new_session_id(SystemRandom()),
        session_db_path=home / "sessions.db",
        admit=signed_in_web((_ORIGIN,)),
        open_file=opened,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_ORIGIN)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    site = root / "workspace" / "site"
    site.mkdir(parents=True)
    _ = (site / "index.html").write_bytes(_PAGE)
    _ = (root / "private.txt").write_bytes(b"outside")
    return root


async def _issue(browser: httpx.AsyncClient, path: str = "site/index.html") -> dict[str, str]:
    signed = await browser.post(_ISSUE, json={"path": path}, headers=_AUTH)
    assert signed.status_code == 200 and signed.headers["cache-control"] == "no-store"
    return _GRANT.validate_json(signed.content)


async def test_only_a_session_can_issue_but_the_frame_needs_no_cookie(home: Path) -> None:
    async with _browser(home, [0]) as browser:
        assert (await browser.post(_ISSUE, json={"path": "site/index.html"})).status_code == 401
        assert (await browser.get("/api/preview/invalid/site/index.html")).status_code == 403
        _ = (home / "workspace" / "note.txt").write_text("note")
        for wrong in ("note.txt", "absent.html", "", "bad\x00.html"):
            refused = await browser.post(_ISSUE, json={"path": wrong}, headers=_AUTH)
            assert refused.status_code == 404


async def test_site_uses_only_its_grant_at_the_admitted_https_origin(home: Path) -> None:
    async with _browser(home, [0]) as browser:
        grant = await _issue(browser, str(home / "workspace/site/index.html"))
        assert grant["base_path"] == ""
        prefix = f"/api/preview/{grant['token']}/"
        assert grant["url"] == prefix + "site/index.html"
        assert len(grant["token"]) == 43
        proxy = {
            "Host": "127.0.0.1:8080",
            "X-Forwarded-Host": "web.example.test",
            "X-Forwarded-Proto": "https",
        }
        page = await browser.get(grant["url"], headers=proxy)
        assert page.status_code == 200 and page.content == _PAGE + HTML_BRIDGE
        assert page.headers["content-type"] == "text/html; charset=utf-8"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert page.headers["content-disposition"] == "inline"
        assert page.headers["x-content-type-options"] == "nosniff"
        _check_policy(page.headers["content-security-policy"], _ORIGIN + prefix)


def _check_policy(csp: str, prefix: str) -> None:
    assert "sandbox allow-scripts" in csp and "allow-same-origin" not in csp
    assert "allow-top-navigation" not in csp and "frame-ancestors 'self'" in csp
    directives = dict(part.split(" ", 1) for part in csp.split("; "))
    for name in ("script-src", "style-src", "connect-src"):
        network = [s for s in directives[name].split() if s.startswith("http")]
        assert network == [prefix]
        assert "'self'" not in directives[name]


async def test_raw_media_keeps_its_session_boundary_and_original_bytes(home: Path) -> None:
    async with _browser(home, [0]) as browser:
        page = await browser.get((await _issue(browser))["url"])
        raw = await browser.get(_MEDIA, params={"path": "site/index.html"}, headers=_AUTH)
        assert raw.content == _PAGE and raw.headers["etag"] != page.headers["etag"]
        assert raw.headers["content-disposition"].startswith("attachment;")
        assert raw.headers["cross-origin-resource-policy"] == "same-origin"
        assert "access-control-allow-origin" not in raw.headers
        assert (await browser.get(_MEDIA, params={"path": "site/index.html"})).status_code == 401


async def test_site_assets_use_literal_paths_types_and_anonymous_cors(home: Path) -> None:
    async with _browser(home, [0]) as browser:
        signed = await browser.post(
            _ISSUE,
            headers=_AUTH,
            params={"host": "remote"},
            json={
                "path": "index.html",
                "source_item_id": "item",
                "via": ["site/notes.md"],
            },
        )
        entry = _GRANT.validate_json(signed.content)["url"]
        assert entry.endswith("/site/index.html")
        for suffix, mime in {
            "css": "text/css; charset=utf-8",
            "js": "text/javascript; charset=utf-8",
            "mjs": "text/javascript; charset=utf-8",
            "json": "application/json; charset=utf-8",
            "map": "application/json; charset=utf-8",
            "woff2": "font/woff2",
            "woff": "font/woff",
            "ttf": "font/ttf",
            "otf": "font/otf",
            "svg": "image/svg+xml",
            "wasm": "application/wasm",
            "png": "image/png",
        }.items():
            _ = (home / "workspace" / f"a %23.{suffix}").write_bytes(b"contents")
            path = entry.removesuffix("site/index.html") + f"a%20%2523.{suffix}?host=wrong"
            asset = await browser.get(
                path, headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"}
            )
            assert asset.content == b"contents"
            assert asset.headers["content-type"] == mime
            assert asset.headers["content-disposition"] == "inline"
            assert asset.headers["referrer-policy"] == "no-referrer"
            assert asset.headers["access-control-allow-origin"] == "*"
            assert asset.headers["cross-origin-resource-policy"] == "cross-origin"
            assert asset.headers["x-content-type-options"] == "nosniff"
            assert "sandbox" in asset.headers["content-security-policy"]
            part = await browser.get(path, headers={"Range": "bytes=0-2"})
            assert part.status_code == 206 and part.content == b"con"


@pytest.mark.parametrize("outside", [False, True])
async def test_site_bounds_survive_link_substitution(home: Path, *, outside: bool) -> None:
    site = home / "outside" if outside else home / "workspace"
    site.mkdir(exist_ok=True)
    entry = site / "a b.HTM"
    _ = entry.write_bytes(_PAGE)
    (site / "link").symlink_to(home)
    (site / "alias.css").symlink_to(home / "private.txt")
    async with _browser(home, [0]) as browser:
        grant = await _issue(browser, "~/outside/a%20b.HTM" if outside else "a%20b.HTM")
        assert grant["base_path"] == (str(site) if outside else "")
        url = grant["url"]
        assert url.endswith("/a%20b.HTM")
        assert (await browser.get(url)).content == _PAGE + HTML_BRIDGE
        root = url.removesuffix("a%20b.HTM")
        for escape in (
            "",
            "%2e%2e/private.txt",
            "%2Fprivate.txt",
            "bad%00",
            "a%0Ab",
            "a%C2%85b",
            "a%5Cb",
            "alias.css",
            "link/private.txt",
        ):
            assert (await browser.get(root + escape)).status_code in (403, 404), escape
        entry.unlink()
        entry.symlink_to(home / "private.txt")
        assert (await browser.get(url)).status_code == 403
        refused = await browser.post(_ISSUE, json={"path": str(entry)}, headers=_AUTH)
        assert refused.status_code == 403


@pytest.mark.parametrize("outside", [True, False])
async def test_site_under_a_directory_alias_is_pinned_at_issue(
    home: Path, *, outside: bool
) -> None:
    site = home / "physical %23"
    site.mkdir()
    _ = (site / "index.html").write_bytes(_PAGE)
    _ = (site / "style.css").write_bytes(b"p { color: navy }")
    alias = home / "tmp" if outside else home / "workspace"
    if not outside:
        _ = alias.rename(home / "original")
    alias.symlink_to(site, target_is_directory=True)
    async with _browser(home, [0]) as browser:
        grant = await _issue(browser, "~/tmp/index.html" if outside else "index.html")
        assert grant["base_path"] == (str(site) if outside else "")
        page = await browser.get(grant["url"])
        assert page.status_code == 200 and page.content == _PAGE + HTML_BRIDGE
        css_url = grant["url"].removesuffix("index.html") + "style.css"
        css = await browser.get(css_url)
        assert css.status_code == 200 and css.content == b"p { color: navy }"
        for response in (page, css):
            assert "x-meiva-site-entry" not in response.headers
            assert "x-meiva-site-root" not in response.headers
        alias.unlink()
        alias.symlink_to(home, target_is_directory=True)
        assert (await browser.get(css_url)).content == css.content
        assert (await browser.get(css_url.replace("style.css", "private.txt"))).status_code == 404


@pytest.mark.parametrize("outside", [True, False])
async def test_replacing_the_bound_directory_cannot_redirect_reads(
    home: Path, *, outside: bool
) -> None:
    site = home / ("external" if outside else "workspace")
    site.mkdir(exist_ok=True)
    _ = (site / "index.html").write_bytes(_PAGE)
    _ = (site / "style.css").write_bytes(b"p {}")
    _ = (home / "style.css").write_bytes(b"private")
    async with _browser(home, [0]) as browser:
        grant = await _issue(browser, "~/external/index.html" if outside else "index.html")
        css_url = grant["url"].removesuffix("index.html") + "style.css"
        assert (await browser.get(css_url)).content == b"p {}"
        _ = site.rename(home / "original")
        site.symlink_to(home, target_is_directory=True)
        assert (await browser.get(css_url)).status_code == 403


@pytest.mark.parametrize(
    "name",
    ["Report 9.41\u202fPM", "\U0001f468\u200d\U0001f469\u200d\U0001f467", "a\u3000b", "100% #1?"],
    ids=["narrow space", "joined emoji", "wide space", "url characters"],
)
@pytest.mark.parametrize("outside", [True, False])
async def test_a_site_opens_whatever_its_files_are_called(
    home: Path, name: str, *, outside: bool
) -> None:
    """The names a workspace file link may hold, for the page itself and what it loads."""
    site = home / ("external" if outside else "workspace") / name
    site.mkdir(parents=True)
    _ = (site / f"{name}.html").write_bytes(_PAGE)
    _ = (site / f"{name}.css").write_bytes(b"p {}")
    async with _browser(home, [0]) as browser:
        url = (await _issue(browser, quote(str(site / f"{name}.html"))))["url"]
        assert (await browser.get(url)).content == _PAGE + HTML_BRIDGE
        assert (await browser.get(url.removesuffix("html") + "css")).content == b"p {}"


@pytest.mark.parametrize("href", ["bad%00.html", "a%0Ab.html", "a%C2%85b.html", "a%5Cb.html"])
async def test_a_name_no_file_link_may_hold_is_refused(home: Path, href: str) -> None:
    async with _browser(home, [0]) as browser:
        refused = await browser.post(_ISSUE, json={"path": href}, headers=_AUTH)
        assert refused.status_code == 404
        assert refused.json() == {"error": "Invalid preview path"}


async def test_ranges_and_validators_describe_the_augmented_document(home: Path) -> None:
    async with _browser(home, [0]) as browser:
        url = (await _issue(browser))["url"]
        page = await browser.get(url)
        etag = page.headers["etag"]
        size, boundary = len(page.content), len(_PAGE)
        for start, stop in (
            (boundary - 5, boundary + 10),
            (boundary + 2, boundary + 16),
            (size - 12, size),
        ):
            part = await browser.get(
                url, headers={"Range": f"bytes={start}-{stop - 1}", "If-Range": etag}
            )
            assert part.status_code == 206 and part.content == page.content[start:stop]
            assert part.headers["content-range"] == f"bytes {start}-{stop - 1}/{size}"
        beyond = await browser.get(url, headers={"Range": f"bytes={size}-"})
        assert beyond.status_code == 416 and beyond.headers["content-range"] == f"bytes */{size}"
        cached = await browser.get(url, headers={"If-None-Match": etag})
        assert cached.status_code == 304 and not cached.content


async def test_sliding_expiry_and_least_recently_used_eviction(home: Path) -> None:
    now = [0.0]
    async with _browser(home, now) as browser:
        first = (await _issue(browser))["url"]
        second = (await _issue(browser))["url"]
        for _ in range(254):
            _ = await _issue(browser)
        now[0] = 1799
        assert (await browser.get(first)).status_code == 200
        _ = await _issue(browser)
        assert (await browser.get(second)).status_code == 403
        now[0] = 1800
        assert (await browser.get(first)).status_code == 200
        now[0] += 1800
        assert (await browser.get(first)).status_code == 403
