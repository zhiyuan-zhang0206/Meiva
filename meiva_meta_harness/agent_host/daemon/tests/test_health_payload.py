"""The `/healthz` payload `base.daemon.health` serves, and the health ports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.daemon import health
from base.host.env.health_ports import health_port
from base.native_process import loaded_commit
from base.paths import meiva_home
from meiva_meta_harness.agent_host.daemon.tests._health_helpers import (
    find_free_port,
    http_get,
    json_object,
)
from meiva_meta_harness.agent_host.daemon.tests.health_support import unknown_image
from meiva_meta_harness.agent_host.daemon.tests.probe_resources import commit_source


@pytest.mark.asyncio
async def test_healthz_body_carries_home(tmp_path: Path) -> None:
    """`home` is in the payload at all — the field the cross-cluster check reads."""
    port = find_free_port()
    server = await health.start_health_server(
        "agent_host", home=meiva_home(), port=port, image=unknown_image()
    )
    try:
        _status, body = await http_get(port, "/healthz")
        assert json.loads(body)["home"] == str(meiva_home())
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
async def test_healthz_reports_the_home_the_caller_passes(tmp_path: Path) -> None:
    another = tmp_path / "another-unit-home"
    port = find_free_port()
    server = await health.start_health_server(
        "agent_host", port=port, home=another, image=unknown_image()
    )
    try:
        _status, body = await http_get(port, "/healthz")
        assert json.loads(body)["home"] == str(another) != str(meiva_home())
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
async def test_healthz_body_carries_the_daemons_own_commit(tmp_path: Path) -> None:
    sha = commit_source(tmp_path, "loaded image")
    image = loaded_commit.LoadedCommit.capture(tmp_path)
    port = find_free_port()
    server = await health.start_health_server(
        "agent_host", home=meiva_home(), port=port, image=image
    )
    try:
        _status, body = await http_get(port, "/healthz")
        assert json.loads(body)["sha"] == sha
        assert commit_source(tmp_path, "checkout advanced") != sha
        status, body = await http_get(port, "/healthz")
        assert status == 200
        assert json.loads(body)["sha"] == sha
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
async def test_healthz_reports_an_unfrozen_process_as_unknown() -> None:
    """A daemon that froze no commit says so rather than omitting the key — an
    absent field reads to a probe as an old daemon that predates this payload,
    a null reads as "this process cannot vouch for its code"."""
    image = unknown_image()
    port = find_free_port()
    server = await health.start_health_server(
        "agent_host", home=meiva_home(), port=port, image=image
    )
    try:
        _status, body = await http_get(port, "/healthz")
        assert json.loads(body)["sha"] is None
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
@pytest.mark.parametrize("sha", ["c0ffee1234", None])
async def test_healthz_retains_explicit_loaded_image_after_source_changes(
    tmp_path: Path, sha: str | None
) -> None:
    """A bound server reports its captured image, including an honest unknown."""

    sha = commit_source(tmp_path, "captured image") if sha is not None else None
    image = loaded_commit.LoadedCommit.capture(tmp_path)
    assert commit_source(tmp_path, "replacement image") != sha
    port = find_free_port()
    server = await health.start_health_server(
        "agent_host", home=meiva_home(), port=port, image=image
    )
    try:
        for _ in range(2):
            status, body = await http_get(port, "/healthz")
            payload = json_object(body)
            assert status == 200
            assert payload["sha"] == sha
            assert payload["readiness"] == "ok"
        assert image.source_root == tmp_path
        assert image.sha == sha
    finally:
        await health.stop_health_server(server)


def test_health_port_env_override() -> None:
    environment = {"MEIVA_AGENT_HOST_HEALTH_PORT": "9999"}

    def read(name: str) -> str | None:
        return environment.get(f"MEIVA_{name.upper()}")

    assert health_port("agent_host", read_field=read) == 9999


def test_health_port_unknown_raises_key_error() -> None:
    """Unregistered daemon name — fail fast (no silent fallback)."""
    with pytest.raises(KeyError):
        health_port(
            "never_registered_daemon",
            read_field=lambda _name: None,
        )
