# meiva:note
# The Rust desktop app consumes the same origin/default-port cases; this owner test keeps the
# checked-in fixture derived from the host deploy config.
from __future__ import annotations

import json
from pathlib import Path

from meiva_meta_harness.host.net.browser_origins import browser_origin_of
from meiva_meta_harness.host_deploy.config import (
    DEFAULT_BROWSER_PORT,
    HostUnitConfig,
    LocalDeployConfig,
)

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "app_origins.json"
_BROWSER_ORIGIN = "https://meiva.example.com"


def _deploy_fixture() -> LocalDeployConfig:
    return LocalDeployConfig(
        python_bin=Path("/opt/deploy/python3"),
        uv_bin=Path("/opt/deploy/uv"),
        host_label="io.meiva.host.fixture",
        host=HostUnitConfig(
            browser_origins=(_PUBLIC_ORIGIN,),
            browser_session_db=Path("/opt/deploy/state/browser-sessions.sqlite3"),
        ),
    )


def _deploy_default_port() -> int:
    deploy = _deploy_fixture()
    assert deploy.browser_port == DEFAULT_BROWSER_PORT
    return deploy.browser_port


def build_fixture() -> dict[str, object]:
    deploy = _deploy_fixture()
    port = _deploy_default_port()
    cases: list[dict[str, object]] = [
        {
            "name": "bare_host_gets_the_deploy_browser_port",
            "input": "box.local",
            "expected": f"http://box.local:{port}/",
        },
        {
            "name": "host_and_port_is_kept",
            "input": "10.0.0.3:3100",
            "expected": "http://10.0.0.3:3100/",
        },
        {
            "name": "http_without_a_port_gets_the_deploy_browser_port",
            "input": "http://box.local",
            "expected": f"http://box.local:{port}/",
        },
        {
            "name": "https_keeps_its_default_port",
            "input": "https://Console.Example/login?next=%2F#top",
            "expected": "https://console.example/",
        },
        {
            "name": "explicit_https_port_is_kept_and_the_path_is_dropped",
            "input": "https://box.local:8443/pages/home",
            "expected": "https://box.local:8443/",
        },
        {
            "name": "explicit_http_port_is_kept_and_the_path_is_dropped",
            "input": "http://box.local:3100/api",
            "expected": "http://box.local:3100/",
        },
        {
            "name": "query_and_fragment_are_dropped",
            "input": "http://box.local?x=1#fragment",
            "expected": f"http://box.local:{port}/",
        },
        {
            "name": "credentials_are_dropped",
            "input": "http://user:secret@box.local:3100/api",
            "expected": "http://box.local:3100/",
        },
        {
            "name": "ipv6_host_keeps_brackets_and_explicit_port",
            "input": "http://[::1]:3100/x",
            "expected": "http://[::1]:3100/",
        },
        {
            "name": "whitespace_is_trimmed",
            "input": "  https://box.local/  ",
            "expected": "https://box.local/",
        },
        {"name": "blank_is_refused", "input": "   ", "error": True},
        {"name": "non_http_scheme_is_refused", "input": "ftp://box.local", "error": True},
        {"name": "missing_host_is_refused", "input": "http://", "error": True},
    ]
    for case in cases:
        if case.get("error") is True:
            continue
        expected = str(case["expected"])
        assert browser_origin_of(expected) == expected.removesuffix("/"), expected
    public_origin = deploy.host.browser_origins[0]
    default_entry_url = f"http://127.0.0.1:{deploy.browser_port}"
    assert browser_origin_of(default_entry_url) == default_entry_url.removesuffix("/")
    assert browser_origin_of(public_origin) == public_origin
    return {
        "default_browser_port": port,
        "default_entry_url": default_entry_url,
        "public_origin": public_origin,
        "normalize_cases": cases,
    }


def render_fixture() -> str:
    return json.dumps(build_fixture(), indent=2) + "\n"


def test_the_shared_fixture_is_fresh_from_the_host_deploy_owner() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == render_fixture()
