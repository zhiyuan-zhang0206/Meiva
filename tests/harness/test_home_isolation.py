"""Check that pytest isolates the developer home and cluster settings."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from base.paths.home import resolve_meiva_home


def _real_home() -> Path:
    return Path.home() / ".meiva"


def test_home_is_not_the_operators_real_home() -> None:
    """The resolved home is the session's tmpfs home, not `~/.meiva`.

    This is the single fact everything else follows from — boot loads
    `$MEIVA_HOME/.env` and force-assigns its cluster keys, and the CLI's `.env`
    writers land beside it, so if it points at the real home a test can read or
    rewrite the operator's live cluster config.
    """
    home = resolve_meiva_home()
    assert home != _real_home(), (
        f"the resolved home is the operator's real home ({home}). MEIVA_HOME was set too "
        "late — see the env block at the top of tests/fixtures/env_bootstrap.py."
    )
    assert home == Path(os.environ["MEIVA_HOME"])


def test_cluster_secret_is_the_test_secret_not_the_real_one() -> None:
    """The production cluster secret is not in this process.

    `MEIVA_CLUSTER_SECRET` is in `derived_env_keys()`, which
    `_enforce_cluster_env_authority()` assigns unconditionally (`os.environ[key] =
    val`) — so a real `.env` on the resolved path does not merely win a tie, it
    overwrites the value env_bootstrap set moments earlier.
    """
    assert os.environ["MEIVA_CLUSTER_SECRET"] == "test-cluster-secret"  # noqa: S105 — the fixture value


def test_data_plane_and_gateway_urls_are_not_the_real_ones() -> None:
    """db/redis/gateway URLs are the suite's own, not whatever this box is enrolled with.

    All three are `derived_env_keys()`. The gateway URL is the one that reaches off
    the box, so it is asserted against the reserved-by-RFC-2606 `.invalid` host
    the suite pins rather than merely "not the real value".
    """
    assert os.environ["MEIVA_GATEWAY_URL"] == "http://test-gateway.invalid:8000"
    for key in ("MEIVA_DB_URL", "MEIVA_REDIS_URL"):
        assert "127.0.0.1" in os.environ[key] or "localhost" in os.environ[key]


# meiva:note
# No import-time fetch to a live gateway.
#
# The config source is role-derived (MEIVA_CONFIG_SOURCE is gone): this test
# process is agent-runner-only, so without the suite's pin its Settings build
# would call `inject_config_from_gateway()` and make a real authenticated GET
# to whatever gateway URL leaked into the env — at import, before any fixture
# exists, so no fixture can reach it. The suite
# pins MEIVA_CONFIG_FETCH=skip in the env_bootstrap env block; asserting it here is
# the guard that the pin stays.
def test_config_fetch_is_skipped() -> None:
    assert os.environ.get("MEIVA_CONFIG_FETCH") == "skip"


# meiva:note
# `tests/components/lifecycle/native_root/conftest.py` rewrites os.environ when it is
# registered, unless it finds the repo-root conftest already registered. It finds it by
# path, so moving or renaming the root conftest silently turns the rewrite on for every
# run that collects `tests/`.
def test_the_native_root_conftest_defers_to_the_repo_root_conftest(
    pytestconfig: pytest.Config,
) -> None:
    from tests.components.lifecycle.native_root import conftest as native_root

    repo_conftest = Path(native_root.__file__ or "").parents[4] / "conftest.py"
    assert repo_conftest.is_file()
    assert pytestconfig.pluginmanager.get_plugin(str(repo_conftest)) is not None

    before = dict(os.environ)
    native_root.pytest_configure(pytestconfig)

    assert dict(os.environ) == before, "native_root's configure hook rewrote the environment"
