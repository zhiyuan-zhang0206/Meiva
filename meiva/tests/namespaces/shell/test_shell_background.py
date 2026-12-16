# meiva:note
# `meiva.shell.run_background`: the SDK entry's argument checks, which run before it asks the agent host for a session. A run's session, log and completion notice are the agent host's, tested with the host in `services/agent_runner/agent_host/invocation/host_runtime/tests/test_host_shells.py`.
from typing import Any

import pytest

import meiva

pytestmark = [pytest.mark.usefixtures("sdk_model_owner")]


def test_run_background_rejects_empty_cmd() -> None:
    with pytest.raises(ValueError, match="cmd cannot be empty"):
        meiva.shell.run_background("   ", name="test-empty", timeout=120)


def test_run_background_rejects_unknown_notify() -> None:
    with pytest.raises(ValueError, match="notify must be one of"):
        meiva.shell.run_background("echo hi", name="test-notify", timeout=120, notify="success")


def test_run_background_requires_name() -> None:
    with pytest.raises(TypeError):
        meiva.shell.run_background("echo hi")  # type: ignore[call-arg]


def test_run_background_rejects_removed_keep_and_ttl_kwargs() -> None:
    fn: Any = meiva.shell.run_background
    with pytest.raises(TypeError):
        fn("echo hi", name="test-keep", timeout=60, keep=True)
    with pytest.raises(TypeError):
        fn("echo hi", name="test-ttl", ttl=60)
