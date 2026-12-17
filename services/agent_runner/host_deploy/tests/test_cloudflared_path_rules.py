"""Ordered per-hostname path rules, and golden equivalence with the two retired public ingresses.

The golden tests carry the two live tunnel configs (tunnel ids, hostnames and Access tags redacted)
and the path allowlists of the httpd routers behind them. An evaluator walks a cloudflared ingress
the way cloudflared does (first rule whose hostname matches and whose path regex searches the
path), then follows a legacy hit into the httpd allowlist it used to land on. For every sample path
the rendered single-origin config reaches the front door exactly when the legacy chain reached a
backend. Methods and query strings are the host's half; see test_public_method_allowlist.py.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

import pytest
import yaml

from services.agent_runner.host_deploy.plist import (
    CloudflaredPathRule,
    render_cloudflared_config,
)

_U7 = "[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_U4 = "[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_AGENT = "0190a000-0000-7000-8000-00000000f00d"
_ATTACHMENT = "00000000-0000-4000-9000-00000000f019"
_FRONT = "http://127.0.0.1:8280"


def test_hostnames_without_rules_go_to_the_origin_and_rules_keep_their_order() -> None:
    text = render_cloudflared_config(
        tunnel="t-1",
        credentials_file=Path("/h/t-1.json"),
        hostnames=("a.example.test", "b.example.test", "c.example.test"),
        origin_port=8280,
        path_rules={
            "b.example.test": (
                CloudflaredPathRule(path="^/mcp($|/)", port=8280),
                CloudflaredPathRule(path="^/login$", port=8290),
            ),
            "c.example.test": (),
        },
    )
    assert text == (
        "tunnel: t-1\ncredentials-file: /h/t-1.json\ningress:\n"
        "  - hostname: a.example.test\n    service: http://127.0.0.1:8280\n"
        "  - hostname: b.example.test\n    path: '^/mcp($|/)'\n    service: http://127.0.0.1:8280\n"
        "  - hostname: b.example.test\n    path: '^/login$'\n    service: http://127.0.0.1:8290\n"
        "  - hostname: b.example.test\n    service: http_status:404\n"
        "  - hostname: c.example.test\n    service: http_status:404\n"
        "  - service: http_status:404\n"
    )
    assert _ingress(text)[1]["path"] == "^/mcp($|/)"


@pytest.mark.parametrize(
    "rules",
    [
        {"other.test": (CloudflaredPathRule(path="^/", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="/api", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="^/(?!api)", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="^/(a)\\1", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="^/a'b", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="^/a\nb", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="^/(", port=8280),)},
        {"a.test": (CloudflaredPathRule(path="^/", port=0),)},
    ],
)
def test_bad_path_rules_fail_fast(rules: dict[str, Sequence[CloudflaredPathRule]]) -> None:
    with pytest.raises(ValueError):
        _ = render_cloudflared_config(
            tunnel="t",
            credentials_file=Path("/c.json"),
            hostnames=("a.test",),
            origin_port=8280,
            path_rules=rules,
        )


def _doc(text: str) -> dict[str, object]:
    return cast("dict[str, object]", yaml.safe_load(text))


def _ingress(text: str) -> list[dict[str, str]]:
    return cast("list[dict[str, str]]", _doc(text)["ingress"])


def _route(ingress: list[dict[str, str]], hostname: str, path: str) -> str:
    for rule in ingress:
        if rule.get("hostname", hostname) != hostname:
            continue
        if "path" in rule and not re.search(rule["path"], path):
            continue
        return rule["service"]
    raise AssertionError("cloudflared ingress must end with a catch-all")


def _matches_any(patterns: Sequence[str]) -> Callable[[str], bool]:
    return lambda path: any(re.fullmatch(pattern, path) for pattern in patterns)


# -- laptop-air: one Access-protected hostname, /api to the httpd on :8000, the rest to :3000. ----

_laptop_air_HOST = "chat.example.test"
_laptop_air_LIVE = f"""
tunnel: REDACTED
credentials-file: /Users/u/.cloudflared/REDACTED.json
originRequest:
  access:
    required: true
    teamName: team
    audTag:
      - aud
ingress:
  - hostname: {_laptop_air_HOST}
    path: ^/(api|pages|grafana)(/|$)
    service: http://127.0.0.1:8000
  - hostname: {_laptop_air_HOST}
    service: http://127.0.0.1:3000
  - service: http_status:404
protocol: http2
"""

# The httpd allowlists' path halves, verbatim (method and query conditions are the host's half).
_laptop_air_HTTPD_3000 = (r"/(|node/?|login/?|control|icon\.svg|_next/static(?:/[A-Za-z0-9._~%-]+)+)",)
_laptop_air_HTTPD_8000 = (
    r"/api/schedules/(?:start|stop|run-now|delete)",
    r"/api/attention/focus",
    r"/api/auth/(?:login|logout)",
    r"/api/auth/check",
    rf"/api/agents/{_U7}/(?:inbox|turns/[1-9][0-9]{{0,18}}/cancel)",
    rf"/api/agents/{_U7}/(?:questions/answers|view|attachments/{_U4}/(?:parts|discard))",
    r"/api/agents(?:/aliases/[1-9][0-9]{0,18})?",
    rf"/api/agents/{_U7}/history",
    r"/api/commands",
    rf"/api/agents/{_U7}/commands",
    rf"/api/agents/{_U7}/steps",
    r"/api/schedules(?:/(?:item|runs|logs))?",
    r"/api/chat/live/agents",
    r"/api/status/live",
    r"/api/status/usage",
    r"/api/status/balances",
    rf"/api/agents/{_U7}/(?:questions|files/(?:list|content|raw)|attachments/{_U4})",
    rf"/api/agents/{_U7}/stream",
    rf"/api/agents/{_U7}/timeline",
    rf"/api/agents/{_U7}/activity",
    rf"/api/agents/{_U7}/workspace/(?:to-user|ongoing)",
)

# The fleet config's path_rules for this hostname: the same allowlist, all toward the front door.
laptop_air_PATH_RULES = tuple(
    CloudflaredPathRule(path=path, port=8280)
    for path in (
        r"^/(|node/?|login/?|control|icon\.svg|_next/static(?:/[A-Za-z0-9._~%-]+)+)$",
        r"^/api/schedules(?:/(?:start|stop|run-now|delete|item|runs|logs))?$",
        r"^/api/attention/focus$",
        r"^/api/auth/(?:login|logout|check)$",
        r"^/api/agents(?:/aliases/[1-9][0-9]{0,18})?$",
        r"^/api/commands$",
        r"^/api/chat/live/agents$",
        r"^/api/status/(?:live|usage|balances)$",
        rf"^/api/agents/{_U7}/(?:inbox|turns/[1-9][0-9]{{0,18}}/cancel|questions/answers|view"
        rf"|history|commands|steps|questions|files/(?:list|content|raw)|stream|timeline|activity"
        rf"|workspace/(?:to-user|ongoing)|attachments/{_U4}(?:/(?:parts|discard))?)$",
    )
)

_laptop_air_PATHS = (
    "/",
    "/node",
    "/node/",
    "/login",
    "/login/",
    "/control",
    "/icon.svg",
    "/_next/static/chunks/app-1.js",
    "/_next/static/css/a%20b.css",
    "/api/schedules",
    "/api/schedules/item",
    "/api/schedules/runs",
    "/api/schedules/logs",
    "/api/schedules/start",
    "/api/schedules/stop",
    "/api/schedules/run-now",
    "/api/schedules/delete",
    "/api/attention/focus",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/check",
    "/api/agents",
    "/api/agents/aliases/7",
    "/api/commands",
    "/api/chat/live/agents",
    "/api/status/live",
    "/api/status/usage",
    "/api/status/balances",
    *(
        f"/api/agents/{_AGENT}/{tail}"
        for tail in (
            "inbox",
            "turns/12/cancel",
            "questions/answers",
            "view",
            "history",
            "commands",
            "steps",
            "questions",
            "files/list",
            "files/content",
            "files/raw",
            "stream",
            "timeline",
            "activity",
            "workspace/to-user",
            "workspace/ongoing",
            f"attachments/{_ATTACHMENT}",
            f"attachments/{_ATTACHMENT}/parts",
            f"attachments/{_ATTACHMENT}/discard",
            # near misses
            "turns/0/cancel",
            "files",
            "files/delete",
            "workspace",
            f"attachments/{_AGENT}",
            "inbox/",
            "history/x",
        )
    ),
    # near misses and surfaces that were never public
    "/control/",
    "/node/x",
    "/login/x",
    "/icon.svg/x",
    "/_next/static",
    "/_next/static/",
    "/_next/data/x.json",
    "/_next/image",
    "/favicon.ico",
    "/settings",
    "/pages",
    "/pages/x",
    "/grafana",
    "/grafana/d/1",
    "/api",
    "/api/",
    "/api/agents/",
    "/api/agents/aliases/0",
    "/api/agents/aliases/x",
    "/api/schedules/",
    "/api/schedules/other",
    "/api/auth",
    "/api/auth/token",
    "/api/status",
    "/api/status/other",
    "/api/agents/not-a-uuid/history",
    "/api/agents/0190a000-0000-4c37-8a0a-94fb6b33f1a2/history",
    "/mcp",
    "/mcp/sse",
    "/oauth/token",
    "/.well-known/oauth-authorization-server",
    "/healthz",
    "/apiary",
    "/xapi/commands",
    "//api/commands",
    "/api//commands",
)


def _laptop_air_legacy(path: str) -> bool:
    service = _route(_ingress(_laptop_air_LIVE), _laptop_air_HOST, path)
    backend = {
        "http://127.0.0.1:8000": _matches_any(_laptop_air_HTTPD_8000),
        "http://127.0.0.1:3000": _matches_any(_laptop_air_HTTPD_3000),
    }
    return service in backend and backend[service](path)


def _laptop_air_rendered() -> str:
    return render_cloudflared_config(
        tunnel="REDACTED",
        credentials_file=Path("/Users/u/.cloudflared/REDACTED.json"),
        hostnames=(_laptop_air_HOST,),
        origin_port=8280,
        access_team="team",
        access_aud=("aud",),
        protocol="http2",
        path_rules={_laptop_air_HOST: laptop_air_PATH_RULES},
    )


@pytest.mark.parametrize("path", _laptop_air_PATHS)
def test_laptop_air_public_paths_match_the_retired_httpd_allowlist(path: str) -> None:
    rendered = _ingress(_laptop_air_rendered())
    assert (_route(rendered, _laptop_air_HOST, path) == _FRONT) is _laptop_air_legacy(path)
    assert _route(rendered, "other.example.test", path) == "http_status:404"


def test_laptop_air_keeps_its_tunnel_access_and_protocol() -> None:
    live, rendered = _doc(_laptop_air_LIVE), _doc(_laptop_air_rendered())
    for key in ("tunnel", "credentials-file", "originRequest", "protocol"):
        assert rendered[key] == live[key]
    assert {r.get("hostname") for r in _ingress(_laptop_air_rendered())} == {
        r.get("hostname") for r in _ingress(_laptop_air_LIVE)
    }
    assert sum(map(_laptop_air_legacy, _laptop_air_PATHS)) > 40  # the sample exercises the allowlist


# -- main-mini: a public-chat hostname that already answered 404, and an MCP/OAuth hostname. --------

_MINI_CHAT, _MINI_MCP = "chat-b.example.test", "mcp.example.test"
_MINI_LIVE = f"""
tunnel: REDACTED
credentials-file: /Users/u/.cloudflared/REDACTED.json
ingress:
  - hostname: {_MINI_CHAT}
    path: ^/api(/|$)
    service: http://localhost:8000
  - hostname: {_MINI_CHAT}
    service: http://localhost:3000
  - hostname: {_MINI_MCP}
    path: ^/(\\.well-known/|oauth/|mcp($|/))
    service: http://127.0.0.1:8280
  - hostname: {_MINI_MCP}
    service: http_status:404
  - service: http_status:404
"""
# Nothing listens on :8000, and the :3000 httpd only accepts a loopback Host header, so no public
# request through the chat hostname ever reached a backend.
MINI_PATH_RULES = {
    _MINI_CHAT: (),
    _MINI_MCP: (CloudflaredPathRule(path=r"^/(\.well-known/|oauth/|mcp($|/))", port=8280),),
}
_MINI_PATHS = (
    "/",
    "/login",
    "/api",
    "/api/agents",
    "/mcp",
    "/mcp/",
    "/mcp/sse",
    "/mcpx",
    "/oauth/token",
    "/oauth",
    "/.well-known/oauth-authorization-server",
    "/.well-known",
    "/healthz",
    "/api/auth/check",
    "/x/mcp",
)


def _mini_legacy(hostname: str, path: str) -> bool:
    return _route(_ingress(_MINI_LIVE), hostname, path) == _FRONT


@pytest.mark.parametrize("hostname", [_MINI_CHAT, _MINI_MCP, "other.example.test"])
@pytest.mark.parametrize("path", _MINI_PATHS)
def test_main_mini_public_paths_match_the_live_tunnel(hostname: str, path: str) -> None:
    rendered = render_cloudflared_config(
        tunnel="REDACTED",
        credentials_file=Path("/Users/u/.cloudflared/REDACTED.json"),
        hostnames=(_MINI_CHAT, _MINI_MCP),
        origin_port=8280,
        path_rules=MINI_PATH_RULES,
    )
    ingress = _ingress(rendered)
    assert (_route(ingress, hostname, path) == _FRONT) is _mini_legacy(hostname, path)
