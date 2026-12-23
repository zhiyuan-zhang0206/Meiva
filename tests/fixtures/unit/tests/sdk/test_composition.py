import pytest


@pytest.mark.parametrize(
    "close_fails",
    [True],
)
def test_sdk_root_closes_its_clients_and_restores_prior_context(
    pytester: pytest.Pytester, close_fails: bool
) -> None:
    pytester.makeconftest(
        f"""
import pytest
from tests.fixtures import env_bootstrap

pytest_plugins = ["tests.fixtures.env_bootstrap", "tests.fixtures.identity_restore"]

import meiva
from meiva.sdk_surface import process_context
from meiva.support.context import MeivaContext
from meiva.support.context.clients import ClientSet
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from meiva.tests.fixtures.sdk import sdk_environment as sdk_environment
from meiva.tests.fixtures.sdk import sdk_identity as sdk_identity

prior = MeivaContext()
process_context.bind_context(prior)
closed = []
original_close = ClientSet.close


def close_owned(self, **kwargs):
    original_close(self, **kwargs)
    closed.append(self)
    if {close_fails!r}:
        raise RuntimeError("sdk-owned-close-failed")


ClientSet.close = close_owned


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    result = yield
    assert meiva.context is prior
    assert len(closed) == 1
    return result
"""
    )
    pytester.makepyfile(
        """
import meiva

def test_function_root(sdk_environment, machine_identity):
    assert meiva.context is sdk_environment
    assert meiva.context.require_host_identity() is machine_identity
"""
    )
    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")
    result.assert_outcomes(passed=1, errors=int(close_fails))
    if close_fails:
        assert "sdk-owned-close-failed" in result.stdout.str()
