"""Every persistent shell session carries an explicit TTL: the SDK entries refuse a missing or
invalid one before they ask the agent host for a session."""

import pytest

import meiva


def test_sessions_new_requires_ttl() -> None:
    """TTL is mandatory (user ruling 2026-08-27): omitting it is a TypeError."""
    with pytest.raises(TypeError):
        meiva.shell.sessions.new("test-no-ttl")  # type: ignore[call-arg]


def test_create_session_requires_ttl() -> None:
    """The internal creation boundary is mandatory too (task #2614): every
    creation path — shells and watchers — must carry a deadline."""
    with pytest.raises(TypeError):
        meiva.shell.sessions.create_session("test-no-ttl")  # type: ignore[call-arg]


@pytest.mark.parametrize("ttl", [0.0, -1.0, float("inf"), float("nan"), 86400.1, 1e9])
def test_sessions_new_rejects_invalid_ttl(ttl: float) -> None:
    with pytest.raises(ValueError, match="ttl"):
        meiva.shell.sessions.new("test-invalid", ttl=ttl)


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("inf"), float("nan"), 86400.1, 1e9])
def test_run_background_rejects_invalid_timeout(timeout: float) -> None:
    with pytest.raises(ValueError, match="ttl"):
        meiva.shell.run_background("true", name="test-invalid", timeout=timeout)


def test_renew_requires_ttl() -> None:
    """Renewal is an explicit action and ttl is mandatory (user ruling
    2026-09-08): omitting it is a TypeError."""
    with pytest.raises(TypeError):
        meiva.shell.sessions.renew(1)  # type: ignore[call-arg]


@pytest.mark.parametrize("ttl", [0.0, -1.0, float("inf"), float("nan"), 86400.1, 1e9])
def test_renew_rejects_invalid_ttl(ttl: float) -> None:
    with pytest.raises(ValueError, match="ttl"):
        meiva.shell.sessions.renew(1, ttl=ttl)
