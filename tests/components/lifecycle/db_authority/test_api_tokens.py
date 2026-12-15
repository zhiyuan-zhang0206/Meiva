"""Machine API tokens of the write generation: the token acceptance matrix.

The generation's secret carries one API token per class. The gateway (API
middleware, bootstrap, webhooks, managed-browser login) accepts the human
cluster secret or the ACTIVE generation's tokens; a runner's ops server
accepts the generation's two tokens and never the human secret; the launcher
delivers each service its class token only while the API is authenticated;
clients present the delivered token first. The ledger side needs no database;
the gateway checks run the real app against the suite's database.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from base.cluster.machine import (
    GatewayAccess,
    GatewayApiTokenMissing,
    MachineRole,
    accepted_digests,
    gateway_auth_headers,
)
from base.cluster.machine.application_listeners import ops_address
from base.cluster.machine.boot import gateway_access_from_boot
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.cluster.port_preflight import serves_off_box
from base.config import get_field, set_field, settings
from base.config.tests.configuration import snapshot_process_config
from base.daemon.http_transport import start_daemon_http
from base.host.db_authority import api, delivery, ledger, model, unit
from base.host.db_authority.admission import admission_inputs
from base.host.net.auth import ClusterSecretMissingError, bearer_header, cookie_name
from base.paths import meiva_home
from base.paths.tests.homes import point_home
from cli.commands.data_plane import bringup
from cli.commands.data_plane.instance.launch_delivery import LaunchDelivery
from services.supervision.roster.service_spec import ServiceSpec, api_access

_HUMAN = "human-" + "h" * 40
_TELEMETRY = "telemetry-" + "t" * 40
_ENDPOINT = "postgresql://meiva@10.0.0.7:6433/meiva"


# meiva:note
# A test has no composition root, so it stands in for the ops daemon's root the way that root
# does: `agent_ops/daemon.py` hands `ops_acceptance` the access it builds from its boot, and here
# a boot built from the fixture-patched settings view describes the same gateway and secret.
def _ops_access() -> GatewayAccess:
    return gateway_access_from_boot(snapshot_process_config())


def _ops_acceptance(*, home: Path, access: GatewayAccess) -> frozenset[str]:
    unit_cap, generation = admission_inputs(home)
    return accepted_digests(access, home=home, unit=unit_cap, generation=generation)


def _tokens(home: Path) -> model.GenerationSecret:
    return ledger.read_secret(home, delivery.active_generation(home))


def _unadmit(home: Path) -> None:
    """The state of a birth that has minted its generation but not admitted it:
    the generation is pending, nothing is active."""
    current = ledger.require_ledger(home)
    ledger.write(home, ledger.replace_ledger_fields(current, active=None, pending=current.active))


@pytest.fixture
def gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_write_generation: Callable[[Path], Any]
) -> Iterator[Path]:
    """A gateway home with an active generation 0 and a published telemetry token, as this
    process's home, with its human secret set."""
    home = (tmp_path / "gateway").resolve()
    home.mkdir(mode=0o700)
    seed_write_generation(home)
    api.ensure_telemetry_token(home, _TELEMETRY)
    # The gateway's bootstrap serves the connection facts its home's `.env` declares.
    (home / ".env").write_text(
        f"MEIVA_DB_URL={settings.data_plane.db_url}\nMEIVA_REDIS_URL={settings.data_plane.redis_url}\n"
    )
    point_home(monkeypatch, home)
    prior_secret = get_field("cluster_secret")
    set_field("cluster_secret", _HUMAN)
    try:
        yield home
    finally:
        set_field("cluster_secret", prior_secret)


def _bearer(token: str) -> str:
    return f"Bearer {token}"


# ── the generation's tokens and the gateway's acceptance ────────────────────


def test_the_generation_mints_distinct_class_tokens(gateway: Path) -> None:
    tokens = _tokens(gateway).api
    assert len({tokens.gateway, tokens.runner}) == 2
    cache: api.AcceptanceCache = {}
    assert api.acceptance(gateway, cache=cache) == {
        "gateway": api.token_digest(tokens.gateway),
        "runner": api.token_digest(tokens.runner),
    }
    # Admission rewrites the ledger: the caller-owned cache follows it.
    _unadmit(gateway)
    assert api.acceptance(gateway, cache=cache) == {}


def test_no_ledger_or_no_active_generation_accepts_no_machine_token(
    tmp_path: Path, gateway: Path
) -> None:
    bare = (tmp_path / "bare").resolve()
    bare.mkdir(mode=0o700)
    assert api.acceptance(bare) == {}
    _unadmit(gateway)  # a pending generation is never accepted
    assert api.acceptance(gateway) == {}


def _login(client: TestClient, password: str) -> int:
    return client.post("/api/auth/login", json={"password": password}).status_code


def _cookie_authenticates(client: TestClient, cookie: str) -> tuple[int, bool]:
    """(`GET /api/agents` status, `/api/auth/check` verdict) presenting only `cookie`."""
    client.cookies.clear()
    headers = {"Cookie": f"{cookie_name()}={cookie}"}
    agents = client.get("/api/agents", headers=headers).status_code
    check = client.get("/api/auth/check", headers=headers).json()["authenticated"]
    return agents, check


# ── the runner's ops server ─────────────────────────────────────────────────


async def _ops_status(digests: frozenset[str] | None, bearer: str | None) -> int:
    async def route(_body: bytes) -> tuple[int, bytes, str]:
        return 200, b"{}", "application/json"

    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={("POST", "/ops"): route},
        auth_digests=digests,
    )
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        auth = "" if bearer is None else f"Authorization: Bearer {bearer}\r\n"
        writer.write(f"POST /ops HTTP/1.1\r\n{auth}Content-Length: 2\r\n\r\n{{}}".encode())
        await writer.drain()
        status = int((await reader.readline()).split(b" ")[1])
        writer.close()
        await writer.wait_closed()
        return status
    finally:
        server.close()
        await server.wait_closed()


def test_gateway_home_ops_accepts_its_generation_never_the_human_secret(gateway: Path) -> None:
    tokens = _tokens(gateway).api
    acceptance = _ops_acceptance(home=meiva_home(), access=_ops_access())
    assert acceptance == frozenset(api.acceptance(gateway).values())
    for token, status in (
        (tokens.gateway, 200),
        (tokens.runner, 200),
        (_HUMAN, 401),
        (None, 401),
        ("x" * 43, 401),
        (api.token_digest(tokens.gateway), 401),  # the server's digest is not a bearer
    ):
        assert asyncio.run(_ops_status(acceptance, token)) == status
    _unadmit(gateway)
    assert (
        asyncio.run(
            _ops_status(_ops_acceptance(home=meiva_home(), access=_ops_access()), tokens.gateway)
        )
        == 401
    )


def test_gateway_home_ops_fails_closed_while_no_generation_is_active(gateway: Path) -> None:
    """Before a birth admits its generation none is active: a gateway home's /ops
    then accepts no bearer at all. It never falls back to an open posture."""
    tokens = _tokens(gateway).api
    _unadmit(gateway)
    acceptance = _ops_acceptance(home=meiva_home(), access=_ops_access())
    assert acceptance == frozenset()
    for token in (tokens.gateway, tokens.runner, _HUMAN, None):
        assert asyncio.run(_ops_status(acceptance, token)) == 401


@pytest.mark.parametrize(
    ("reachable", "bind"),
    [("localhost", "127.0.0.1"), ("10.0.0.5", "0.0.0.0")],  # noqa: S104
)
def test_ops_bind_follows_the_declared_reachable_address(
    reachable: str, bind: str, machine_identity: ConfiguredMachineIdentity
) -> None:
    """The bearer is required either way; only a declared reachable address
    (`MEIVA_MACHINE_HOST`) opens /ops beyond loopback, as it always has for a
    cluster with a secret."""
    machine_identity.set(host=reachable)
    assert ops_address(off_box=serves_off_box(machine=machine_identity)) == bind


def test_ops_without_a_secret_or_capability_refuses_to_serve(gateway: Path) -> None:
    _ = gateway
    with pytest.raises(ClusterSecretMissingError):
        accepted_digests(
            _access(secret="", token=None), home=meiva_home(), unit=None, generation=frozenset()
        )
    # A remote-managed plane keeps no generations: its gateway presents the human secret.
    assert accepted_digests(
        replace(_access(secret=_HUMAN, token=None), remote_plane=True),
        home=meiva_home(),
        unit=None,
        generation=frozenset(),
    ) == frozenset({api.token_digest(_HUMAN)})


# meiva:note
# The acceptance is read from the home it is handed, and a relative one would name whatever
# directory the daemon happens to run in, so it is refused before anything is read.
def test_accepted_digests_refuses_a_relative_home() -> None:
    with pytest.raises(ValueError, match="absolute home"):
        accepted_digests(
            _access(secret=_HUMAN, token=None),
            home=Path("unit/home"),
            unit=None,
            generation=frozenset(),
        )


@pytest.fixture
def runner_home(tmp_path: Path, gateway: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A remote unit home holding an API-bearing capability, as this process's
    home; it holds no human secret."""
    home = (tmp_path / "runner").resolve()
    home.mkdir(mode=0o700)
    issued = unit.issue_bundle(
        gateway,
        unit=unit.UnitIdentity(machine="mini", home=str(home)),
        endpoint=_ENDPOINT,
        ttl_s=600,
        now=time.time(),
        rng=random.SystemRandom(),
    )
    unit.install_bundle(
        home,
        unit.open_bundle(issued.envelope, issued.transport_key, now=time.time()),
        machine="mini",
        served_endpoint=_ENDPOINT,
        probe=lambda _dsn: None,
    )
    point_home(monkeypatch, home)
    prior_secret = get_field("cluster_secret")
    set_field("cluster_secret", "")
    try:
        yield home
    finally:
        set_field("cluster_secret", prior_secret)


def test_the_unit_capability_carries_the_api_admission(gateway: Path, runner_home: Path) -> None:
    tokens = _tokens(gateway).api
    capability = unit.require_unit_capability(runner_home)
    assert capability.api == unit.UnitApi(
        token=tokens.runner,
        gateway=api.token_digest(tokens.gateway),
        telemetry=_TELEMETRY,
    )
    # The unit holds neither the gateway token nor the human secret.
    stored = unit.unit_capability_path(runner_home).read_text()
    assert tokens.gateway not in stored and _HUMAN not in stored
    assert unit.telemetry_bearer(runner_home) == _TELEMETRY
    assert unit.unit_api_delivery(runner_home) == {api.API_TOKEN_ENV: tokens.runner}


def test_remote_unit_ops_accepts_its_generation_never_the_human_secret(
    gateway: Path, runner_home: Path
) -> None:
    tokens = _tokens(gateway).api
    acceptance = _ops_acceptance(home=meiva_home(), access=_ops_access())
    assert acceptance == frozenset(
        {api.token_digest(tokens.gateway), api.token_digest(tokens.runner)}
    )
    for token, status in ((tokens.gateway, 200), (tokens.runner, 200), (_HUMAN, 401)):
        assert asyncio.run(_ops_status(acceptance, token)) == status


# meiva:note
# Every bundle carries the API admission, whose telemetry token is the one the gateway home
# published: a gateway that never started has none to give, so there is no admission-less
# capability.
def test_a_bundle_cannot_be_issued_before_the_gateway_published_its_telemetry_token(
    tmp_path: Path, seed_write_generation: Callable[[Path], Any]
) -> None:
    unstarted = (tmp_path / "unstarted-gateway").resolve()
    unstarted.mkdir(mode=0o700)
    seed_write_generation(unstarted)
    home = (tmp_path / "no-token-runner").resolve()
    home.mkdir(mode=0o700)
    with pytest.raises(unit.UnitCapabilityError, match="start the gateway on this home first"):
        unit.issue_bundle(
            unstarted,
            unit=unit.UnitIdentity(machine="mini", home=str(home)),
            endpoint=_ENDPOINT,
            ttl_s=600,
            now=time.time(),
            rng=random.SystemRandom(),
        )


# ── launch delivery and clients ─────────────────────────────────────────────


def test_launch_delivers_each_service_its_class_token(gateway: Path) -> None:
    tokens = _tokens(gateway).api
    launch = LaunchDelivery(
        home=gateway,
        remote_data_plane=False,
        environment={"MEIVA_MACHINE_SERVE_GATEWAY": "true"},
        env_file={},
    )
    assert bringup.api_delivery("gateway", delivery=launch) == {api.API_TOKEN_ENV: tokens.gateway}
    assert bringup.api_delivery("runner", delivery=launch) == {api.API_TOKEN_ENV: tokens.runner}


def test_a_pure_runner_launch_delivers_its_capability_token(
    gateway: Path, runner_home: Path
) -> None:
    launch = LaunchDelivery(home=runner_home, remote_data_plane=False, environment={}, env_file={})
    assert bringup.api_delivery("runner", delivery=launch) == {
        api.API_TOKEN_ENV: _tokens(gateway).api.runner
    }
    with pytest.raises(RuntimeError, match="cannot launch a gateway-class"):
        bringup.api_delivery("gateway", delivery=launch)


def test_api_class_follows_the_login_class_else_the_single_capability() -> None:
    gw: frozenset[MachineRole] = frozenset({"gateway"})
    runner: frozenset[MachineRole] = frozenset({"agent-runner"})
    both = gw | runner
    assert api_access(ServiceSpec(session="g", cmd="x", capabilities=gw, requires_db=False)) == (
        "gateway"
    )
    assert api_access(
        ServiceSpec(session="r", cmd="x", capabilities=runner, requires_db=False)
    ) == ("runner")
    assert (
        api_access(
            ServiceSpec(
                session="h", cmd="x", capabilities=runner, requires_db=True, profile="agent"
            )
        )
        == "runner"
    )
    assert (
        api_access(ServiceSpec(session="o", cmd="x", capabilities=both, requires_db=False)) is None
    )
    assert (
        api_access(
            ServiceSpec(
                session="d", cmd="x", capabilities=both, requires_db=True, db_access="gateway"
            )
        )
        == "gateway"
    )


def _access(*, secret: str, token: str | None) -> GatewayAccess:
    return GatewayAccess(
        gateway_url="http://gw",
        cluster_secret=secret,
        remote_plane=False,
        machine_token=token,
        launcher_profile=None,
        gateway_home=False,
    )


def test_clients_present_the_delivered_token_first() -> None:
    delivered = "delivered-" + "t" * 32
    assert gateway_auth_headers(_access(secret=_HUMAN, token=None)) == bearer_header(_HUMAN)
    assert gateway_auth_headers(_access(secret=_HUMAN, token=delivered)) == bearer_header(delivered)
    with pytest.raises(GatewayApiTokenMissing):
        gateway_auth_headers(_access(secret="", token=None))


# meiva:note
# A capability is the unit's own token even beside a published file of another value.
def test_the_telemetry_bearer_is_the_capabilitys_else_the_homes_published_token(
    tmp_path: Path, gateway: Path, runner_home: Path
) -> None:
    assert unit.telemetry_bearer(gateway) == _TELEMETRY
    api.ensure_telemetry_token(runner_home, "other-" + "o" * 40)
    assert unit.telemetry_bearer(runner_home) == _TELEMETRY
    unpublished = (tmp_path / "unpublished").resolve()
    unpublished.mkdir(mode=0o700)
    assert unit.telemetry_bearer(unpublished) is None


def test_acceptance_cache_reuses_only_its_owner_and_ledger_revision(gateway: Path) -> None:
    first: api.AcceptanceCache = {}
    second: api.AcceptanceCache = {}
    accepted = api.acceptance(gateway, cache=first)
    assert api.acceptance(gateway, cache=first) is accepted
    assert api.acceptance(gateway, cache=second) == accepted
    assert api.acceptance(gateway, cache=second) is not accepted
    assert api.acceptance(gateway) == accepted
    assert api.acceptance(gateway) is not accepted
    _unadmit(gateway)
    assert api.acceptance(gateway, cache=first) == {}
    assert api.acceptance(gateway, cache=second) == {}


def test_acceptance_cache_keeps_homes_separate_and_fails_closed_on_missing_ledger(
    gateway: Path, tmp_path: Path, seed_write_generation: Callable[[Path], Any]
) -> None:
    other = (tmp_path / "other").resolve()
    other.mkdir(mode=0o700)
    seed_write_generation(other)
    cache: api.AcceptanceCache = {}
    accepted = api.acceptance(gateway, cache=cache)
    other_accepted = api.acceptance(other, cache=cache)
    assert accepted != other_accepted
    _unadmit(other)
    assert api.acceptance(other, cache=cache) == {}
    assert api.acceptance(gateway, cache=cache) is accepted
    ledger.ledger_path(gateway).unlink()
    assert api.acceptance(gateway, cache=cache) == {}


def test_changed_ledger_refusal_is_not_hidden_by_warm_acceptance(gateway: Path) -> None:
    cache: api.AcceptanceCache = {}
    assert api.acceptance(gateway, cache=cache)
    ledger.ledger_path(gateway).write_text("invalid ledger")
    with pytest.raises(ledger.LedgerRefusedError, match="corrupt"):
        api.acceptance(gateway, cache=cache)
