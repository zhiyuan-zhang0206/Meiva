import pytest


def test_global_guard_cycle_does_not_load_the_sdk(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(
        """
import sys
pytest_plugins = [
    "tests.fixtures.env_bootstrap",
    "tests.fixtures.leak_guard",
    "tests.fixtures.identity_restore",
    "tests.fixtures.plugin_registrations",
    "tests.fixtures.guards",
]

def pytest_unconfigure(config):
    assert "meiva" not in sys.modules
    assert "meiva.sdk_surface.install" not in sys.modules
    assert {"base.db", "base.telemetry", "meiva_meta_harness.cli.commands.probe",
                "meiva_meta_harness.desktop.permissions_helper"}.isdisjoint(sys.modules)
"""
    )
    pytester.makepyfile(
        """
import sys

def test_guarded_pure_case(request):
    assert "meiva" not in sys.modules
    assert "meiva.sdk_surface.install" not in sys.modules
    assert {"base.db", "base.telemetry", "meiva_meta_harness.cli.commands.probe",
                "meiva_meta_harness.desktop.permissions_helper"}.isdisjoint(sys.modules)
    assert {"_restore_agent_identity", "_restore_call_counting",
            "_guard_process_exec"} <= set(request.fixturenames)
    assert request.config.pluginmanager.get_plugin("permissions-helper-door-guard") is not None
    assert request.getfixturevalue("sdk_identity") is None
"""
    )
    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")
    result.assert_outcomes(passed=1)
