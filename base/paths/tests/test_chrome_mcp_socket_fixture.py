# meiva:note
# The Rust desktop external-link opener consumes the same socket path cases; this owner test
# keeps the checked-in fixture derived from the path owner.
from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel

from base import paths

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "chrome_mcp_socket_cases.json"
_CUTOVER_HOME = Path(
    "/Users/Shared/.meiva-cutover-main-mini-501/volume/metaharness-history-readonly-294c/node-home"
)
_OTHER_LONG_HOME = Path(
    "/Users/Shared/.meiva-cutover-main-mini-501/volume/metaharness-history-readonly-295c/node-home"
)
_NATURAL_SUFFIX = "/run/chrome-mcp.9222.sock"
_FALLBACK_TEMPLATE = "/tmp/meiva-mcp-{uid}"  # noqa: S108
_BOUNDARY_HOME = Path(
    "/var/" + "a" * (paths.MCP_SUN_PATH_MAX - len(_NATURAL_SUFFIX) - len("/var/"))
)


class _SocketCase(BaseModel):
    name: str
    home: str
    cdp_port: int
    kind: str
    natural_path: str
    socket_path: str
    fallback_filename: str | None = None


class _SocketFixture(BaseModel):
    sun_path_max: int
    fallback_dir_template: str
    cases: list[_SocketCase]


def _case(name: str, home: Path, cdp_port: int) -> dict[str, object]:
    natural = paths.run_dir(home) / f"chrome-mcp.{cdp_port}.sock"
    socket = paths.chrome_mcp_socket(home, cdp_port)
    fallback = paths.mcp_socket_fallback_dir()
    if socket == natural:
        kind = "natural"
        socket_path = str(socket)
        fallback_filename = None
    else:
        kind = "fallback"
        assert socket.parent == fallback
        socket_path = str(socket).replace(str(fallback), _FALLBACK_TEMPLATE, 1)
        fallback_filename = socket.name
    return {
        "name": name,
        "home": str(home),
        "cdp_port": cdp_port,
        "kind": kind,
        "natural_path": str(natural),
        "socket_path": socket_path,
        "fallback_filename": fallback_filename,
    }


def build_fixture() -> dict[str, object]:
    cases = [
        _case("short_home_uses_natural_socket", Path("/var/meiva-rt/first"), 9222),
        _case("short_home_other_port_uses_natural_socket", Path("/var/meiva-rt/first"), 9333),
        _case("boundary_length_still_uses_natural_socket", _BOUNDARY_HOME, 9222),
        _case("long_home_uses_fallback_socket", _CUTOVER_HOME, 9222),
        _case("long_home_other_port_uses_other_fallback_name", _CUTOVER_HOME, 9333),
        _case("other_long_home_has_other_digest", _OTHER_LONG_HOME, 9222),
        _case("unnormalized_home_uses_the_same_digest", _CUTOVER_HOME / "sub" / "..", 9222),
    ]
    return {
        "sun_path_max": paths.MCP_SUN_PATH_MAX,
        "fallback_dir_template": _FALLBACK_TEMPLATE,
        "cases": cases,
    }


def render_fixture() -> str:
    return json.dumps(build_fixture(), indent=2) + "\n"


def test_the_shared_fixture_is_fresh_from_the_path_owner() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == render_fixture()


def test_cases_match_the_path_owner_rules() -> None:
    fixture = _SocketFixture.model_validate_json(_FIXTURE.read_text(encoding="utf-8"))
    uid = os.getuid()
    for case in fixture.cases:
        home = Path(case.home)
        natural = paths.run_dir(home) / f"chrome-mcp.{case.cdp_port}.sock"
        assert str(natural) == case.natural_path, case.name
        actual = paths.chrome_mcp_socket(home, case.cdp_port)
        expected = Path(case.socket_path.replace("{uid}", str(uid)))
        assert actual == expected, case.name
        if case.kind == "natural":
            assert len(str(natural).encode("utf-8")) <= paths.MCP_SUN_PATH_MAX
            assert actual == natural
        else:
            assert actual.parent == paths.mcp_socket_fallback_dir()
            assert actual.name == case.fallback_filename
            assert len(str(actual).encode("utf-8")) <= paths.MCP_SUN_PATH_MAX
