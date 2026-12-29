from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from base.host.net.mcp.config import load_mcp_config, server_url
from mmhr.entrypoints.mcp_daemon.planning.plan import (
    DirectConnect,
    HttpConnect,
    StdioConnect,
    plan_connect,
    unmet_requirement,
)


def plan(spec: Mapping[str, object], *, url: str | None = None) -> object:
    return plan_connect("srv", spec, url=url)


def test_a_command_entry_is_a_stdio_child() -> None:
    assert plan({"command": "npx", "args": ["-y", "tool"], "env": {"K": "v"}}) == StdioConnect(
        command="npx", args=("-y", "tool"), env={"K": "v"}
    )


# meiva:note
# Sharing the child among connections is the session cache's concern, not the transport's.
def test_shared_true_is_still_a_stdio_child() -> None:
    assert isinstance(plan({"command": "x", "shared": True}), StdioConnect)


def test_a_url_entry_is_an_http_endpoint_with_static_headers() -> None:
    assert plan(
        {"url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer k"}},
        url="https://mcp.example.com/mcp",
    ) == HttpConnect(
        server="srv",
        url="https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer k"},
        oauth=False,
    )


def test_an_oauth_url_entry_asks_for_the_authorization_flow() -> None:
    result = plan(
        {"url": "https://mcp.example.com/mcp", "oauth": True}, url="https://mcp.example.com/mcp"
    )
    assert result == HttpConnect(
        server="srv", url="https://mcp.example.com/mcp", headers=None, oauth=True
    )


def test_a_url_wins_over_a_shared_declaration() -> None:
    result = plan({"shared": "browser"}, url="https://mcp.example.com/mcp")
    assert isinstance(result, HttpConnect)


# meiva:note
# `"shared": "browser"` / `"computer_use"` need no child: the daemon dials the service.
def test_a_shared_service_entry_is_dialed_directly() -> None:
    assert plan({"shared": "browser"}) == DirectConnect("browser")
    assert plan({"shared": "computer_use"}) == DirectConnect("computer_use")


def test_builtin_desktop_entries_use_direct_connections(tmp_path: Path) -> None:
    config = load_mcp_config(home=tmp_path)
    for name, expected in (
        ("chrome", DirectConnect("browser")),
        ("computer_use", DirectConnect("computer_use")),
    ):
        spec = config[name]
        assert plan_connect(name, spec, url=server_url(spec)) == expected


# meiva:note
# Silently falling back to a per-connection child would defeat the declared intent.
def test_an_unknown_shared_value_fails_fast() -> None:
    with pytest.raises(ValueError, match="unknown shared value 'mars'"):
        plan({"command": "x", "shared": "mars"})


def test_a_command_entry_must_name_its_command() -> None:
    with pytest.raises(KeyError):
        plan({"args": ["x"]})
    with pytest.raises(TypeError, match="command must be a string"):
        plan({"command": ["x"]})


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"command": "x", "args": ["a", 1]}, "args must be a list of strings"),
        ({"command": "x", "env": {"K": 1}}, "env must map strings to strings"),
    ],
)
def test_malformed_args_or_env_never_reach_the_child(
    spec: Mapping[str, object], message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        plan(spec)


@pytest.mark.parametrize(
    ("requires", "display_available"),
    [({"display": True}, True), ({"display": False}, False), ({}, False), ({}, True)],
)
def test_every_other_requirement_combination_is_met(
    requires: dict[str, bool], display_available: bool
) -> None:
    assert unmet_requirement(requires, display_available=display_available) is None
