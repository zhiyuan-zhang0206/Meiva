"""Rate-limit contract tests for POST /api/auth/login.

The login endpoint is the gateway's only unauthenticated credential check,
so it is protected by a per-IP failure lockout (base/cluster/rate_limit.py):
``gateway.login_max_failures`` consecutive failures lock the IP for
``gateway.login_lockout_seconds`` (defaults 5 / 900);
a successful login resets the counter; lockout expiry restores normal
operation. While locked the endpoint answers 429 + ``Retry-After`` and does
not evaluate the credential at all.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from base import config
from base.cluster import rate_limit
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.cluster.rate_limit import LoginRateLimitConfig, LoginRateLimiter
from gateway.tests.auth.gateway_auth import LOGIN_PASSWORD, seed_login_password
from gateway.tests.auth.gateway_config import (
    GatewayTestClient,
    gateway_config_fields,
    gateway_config_of,
    gateway_test_app,
    gateway_test_client,
    gateway_test_process,
)

_SECRET = "test-cluster-secret"  # noqa: S105 — test fixture


class _FakeClock:
    """Stand-in for the ``time`` module — ``time.time()`` reads a mutable value."""

    def __init__(self) -> None:
        self.t = 1_000_000.0

    def time(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def patch_secret(unit_home: Path) -> Iterator[None]:
    """Enable auth with a known secret and a web login password in the test's own home,
    mirroring test_auth.py."""
    seed_login_password(unit_home)
    with gateway_config_fields(cluster_secret=_SECRET):
        yield


def _wrong_login(
    client: TestClient,
    password: str = "wrong-password",  # noqa: S107 — test fixture
) -> None:
    resp = client.post("/api/auth/login", json={"password": password})
    assert resp.status_code == 401
    assert resp.json()["code"] == "invalid_password"


# ── Endpoint contract ─────────────────────────────────────────────────


def test_sixth_consecutive_failure_is_locked_out(
    *, machine_identity: MachineIdentityReader
) -> None:
    with gateway_test_client(machine=machine_identity) as client:
        for _ in range(config.settings.gateway.login_max_failures):
            _wrong_login(client)
        resp = client.post("/api/auth/login", json={"password": "wrong-password"})
    assert resp.status_code == 429
    body = resp.json()
    assert body["code"] == "login_rate_limited"
    assert body["detail"] == "too many failed login attempts"
    assert body["retryable"] is True
    retry_after = int(resp.headers["retry-after"])
    assert 0 < retry_after <= config.settings.gateway.login_lockout_seconds
    assert body["retry_after_seconds"] == retry_after


def test_correct_password_is_not_evaluated_while_locked(
    *, machine_identity: MachineIdentityReader
) -> None:
    """While locked the credential never reaches the comparison — a correct
    password also gets 429, so the lockout cannot be probed away."""
    with gateway_test_client(machine=machine_identity) as client:
        for _ in range(config.settings.gateway.login_max_failures):
            _wrong_login(client)
        resp = client.post("/api/auth/login", json={"password": LOGIN_PASSWORD})
    assert resp.status_code == 429


def test_successful_login_resets_failure_counter(
    *, machine_identity: MachineIdentityReader
) -> None:
    with gateway_test_client(machine=machine_identity) as client:
        # A success after 4 failures clears the streak...
        for _ in range(config.settings.gateway.login_max_failures - 1):
            _wrong_login(client)
        assert client.post("/api/auth/login", json={"password": LOGIN_PASSWORD}).status_code == 200
        # ...so five more failures are needed before the next lockout.
        for _ in range(config.settings.gateway.login_max_failures):
            _wrong_login(client)
        resp = client.post("/api/auth/login", json={"password": "wrong-password"})
    assert resp.status_code == 429


def test_lockout_expires_and_recovers(*, machine_identity: MachineIdentityReader) -> None:
    window_s = 60
    with gateway_test_client(
        machine=machine_identity, fields={"login_lockout_seconds": window_s}
    ) as client:
        limiter: LoginRateLimiter = client.app.state.login_limiter
        now = time.time()
        # meiva:note
        # The failures arrive through the limiter at the instants the test names: the streak that
        # locked this address ended a second ago, so the lockout has expired without any waiting.
        for _ in range(config.settings.gateway.login_max_failures):
            limiter.record_failure("testclient", now=now - window_s - 1)
        _wrong_login(client)
        resp = client.post("/api/auth/login", json={"password": LOGIN_PASSWORD})
    assert resp.status_code == 200


def test_lockout_holds_until_it_expires(*, machine_identity: MachineIdentityReader) -> None:
    window_s = 60
    with gateway_test_client(
        machine=machine_identity, fields={"login_lockout_seconds": window_s}
    ) as client:
        limiter: LoginRateLimiter = client.app.state.login_limiter
        for _ in range(config.settings.gateway.login_max_failures):
            limiter.record_failure("testclient", now=time.time())
        locked = client.post("/api/auth/login", json={"password": "wrong-password"})
    assert locked.status_code == 429


def test_lockout_is_per_ip(*, machine_identity: MachineIdentityReader) -> None:
    with gateway_test_client(client=("203.0.113.7", 40000), machine=machine_identity) as attacker:
        for _ in range(config.settings.gateway.login_max_failures):
            _wrong_login(attacker)
        assert (
            attacker.post("/api/auth/login", json={"password": "wrong-password"}).status_code == 429
        )
        # A different IP in the same lifespan keeps an independent counter.
        other = GatewayTestClient(attacker.app, client=("203.0.113.8", 40000))
        resp = other.post("/api/auth/login", json={"password": LOGIN_PASSWORD})
        assert resp.status_code == 200
        assert (
            attacker.post("/api/auth/login", json={"password": "wrong-password"}).status_code == 429
        )


def test_login_lockout_is_isolated_between_application_lifespans(
    *, machine_identity: MachineIdentityReader
) -> None:
    with gateway_test_process(machine=machine_identity) as process:
        app_config = gateway_config_of(process.config)
        first = gateway_test_app(process=process, config=app_config)
        second = gateway_test_app(process=process, config=app_config)
        with (
            gateway_test_client(first) as attacker,
            gateway_test_client(second) as independent,
        ):
            assert first.state.login_limiter is not second.state.login_limiter
            for _ in range(config.settings.gateway.login_max_failures):
                _wrong_login(attacker)
            assert (
                attacker.post("/api/auth/login", json={"password": "wrong-password"}).status_code
                == 429
            )
            _wrong_login(independent)
            assert (
                independent.post("/api/auth/login", json={"password": LOGIN_PASSWORD}).status_code
                == 200
            )
            assert (
                attacker.post("/api/auth/login", json={"password": "wrong-password"}).status_code
                == 429
            )


def test_lockout_threshold_and_window_follow_config(
    *, machine_identity: MachineIdentityReader
) -> None:
    """The lockout numbers resolve from config at call time — a cluster can
    tighten the policy without a new release (an earlier task: every user-facing
    limit carries a config home)."""
    with gateway_test_client(
        machine=machine_identity,
        fields={
            "login_max_failures": 2,
            "login_lockout_seconds": 2,
        },
    ) as client:
        _wrong_login(client)  # failure 1 — below the configured threshold
        _wrong_login(client)  # failure 2 — trips it
        resp = client.post("/api/auth/login", json={"password": "wrong-password"})
        assert resp.status_code == 429
        assert 0 < int(resp.headers["retry-after"]) <= 2
        # meiva:note
        # The configured two-second window is over at an instant after it; no waiting needed.
        limiter: LoginRateLimiter = client.app.state.login_limiter
        assert limiter.lockout_remaining("testclient", now=time.time() + 3) == 0


# ── Limiter unit behavior ─────────────────────────────────────────────


def test_limiter_locks_at_threshold_and_restarts_after_expiry() -> None:
    fake = _FakeClock()
    limiter = rate_limit.LoginRateLimiter(
        LoginRateLimitConfig(
            max_failures=config.settings.gateway.login_max_failures,
            lockout_seconds=config.settings.gateway.login_lockout_seconds,
        )
    )
    ip = "203.0.113.9"

    for _ in range(config.settings.gateway.login_max_failures - 1):
        assert limiter.lockout_remaining(ip, now=fake.t) == 0
        limiter.record_failure(ip, now=fake.t)
    assert limiter.lockout_remaining(ip, now=fake.t) == 0

    limiter.record_failure(ip, now=fake.t)
    assert (
        limiter.lockout_remaining(ip, now=fake.t) == config.settings.gateway.login_lockout_seconds
    )
    assert limiter.lockout_remaining("203.0.113.10", now=fake.t) == 0  # other IP untouched

    # Lockout expires and the streak starts fresh: one failure after the
    # window is nowhere near a lockout again.
    fake.t += config.settings.gateway.login_lockout_seconds + 1
    assert limiter.lockout_remaining(ip, now=fake.t) == 0
    limiter.record_failure(ip, now=fake.t)
    for _ in range(config.settings.gateway.login_max_failures - 2):
        limiter.record_failure(ip, now=fake.t)
    assert limiter.lockout_remaining(ip, now=fake.t) == 0
    limiter.record_failure(ip, now=fake.t)
    assert (
        limiter.lockout_remaining(ip, now=fake.t) == config.settings.gateway.login_lockout_seconds
    )


def test_limiter_success_resets_streak() -> None:
    fake = _FakeClock()
    limiter = rate_limit.LoginRateLimiter(
        LoginRateLimitConfig(
            max_failures=config.settings.gateway.login_max_failures,
            lockout_seconds=config.settings.gateway.login_lockout_seconds,
        )
    )
    ip = "203.0.113.11"

    for _ in range(config.settings.gateway.login_max_failures - 1):
        limiter.record_failure(ip, now=fake.t)
    limiter.record_success(ip)
    for _ in range(config.settings.gateway.login_max_failures - 1):
        limiter.record_failure(ip, now=fake.t)
    assert limiter.lockout_remaining(ip, now=fake.t) == 0
    limiter.record_failure(ip, now=fake.t)
    assert (
        limiter.lockout_remaining(ip, now=fake.t) == config.settings.gateway.login_lockout_seconds
    )
