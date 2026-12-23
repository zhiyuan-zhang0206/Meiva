import os
from pathlib import Path

import pytest

import meiva
from base.api_contracts.machine_identity import MachineIdentityReader
from base.clock.system_zone import system_clock
from meiva.support.context import MeivaContext
from meiva.support.context.tests.agents import agent_uuid
from meiva.tests.fixtures.pin_agent import pin_agent


def test_sdk_context_uses_the_prepared_owner_with_a_bare_home(
    unit_home: Path,
    sdk_environment: MeivaContext,
    machine_identity: MachineIdentityReader,
) -> None:
    assert list(unit_home.iterdir()) == []
    assert meiva.context is sdk_environment
    assert meiva.context.clients is sdk_environment.clients
    assert meiva.context.require_host_identity() is machine_identity
    assert agent_uuid(1) == meiva.self.AGENT_ID
    assert meiva.context.clock_factory is not None
    clock = meiva.context.clock_factory()
    system = system_clock(os.environ)
    assert (clock.timezone, clock.authoritative_timezone) == (
        system.timezone,
        system.authoritative_timezone,
    )


def test_repinning_borrows_the_same_clients_and_clock(sdk_environment: MeivaContext) -> None:
    pin_agent(91)
    assert agent_uuid(91) == meiva.self.AGENT_ID
    assert meiva.context.clients is sdk_environment.clients
    assert meiva.context.clock_factory is sdk_environment.clock_factory
    assert meiva.context.host_identity is sdk_environment.host_identity


def test_the_following_case_receives_its_own_context(
    sdk_environment: MeivaContext, request: pytest.FixtureRequest
) -> None:
    assert meiva.context is sdk_environment
    assert agent_uuid(1) == meiva.self.AGENT_ID
    assert {"_restore_agent_identity", "_restore_call_counting"} <= set(request.fixturenames)


@pytest.mark.parametrize("close_fails", [False, True])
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
