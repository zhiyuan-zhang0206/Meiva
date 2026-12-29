import pytest


def test_sdk_root_restores_prior_context_when_a_client_close_fails(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest(
        """
import pytest
from tests.fixtures import env_bootstrap

pytest_plugins = ["tests.fixtures.env_bootstrap", "tests.fixtures.identity_restore"]

import meiva
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.sdk_surface.context.process.model.clients import ClientSet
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
    result.assert_outcomes(passed=1, errors=1)
    assert "sdk-owned-close-failed" in result.stdout.str()
