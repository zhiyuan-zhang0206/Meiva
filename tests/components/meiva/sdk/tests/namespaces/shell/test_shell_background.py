# meiva:note
# `meiva.shell.run_background`: the SDK entry's argument checks, which run before it asks the agent host for a session. A run's session, log and completion notice are the agent host's, tested with the host in `meiva_meta_harness/deploy_tools/composition/tests/host/test_host_shells.py`.

import pytest

import meiva

pytestmark = [pytest.mark.usefixtures("sdk_model_owner")]


def test_run_background_rejects_unknown_notify() -> None:
    with pytest.raises(ValueError, match="notify must be one of"):
        meiva.shell.run_background("echo hi", name="test-notify", timeout=120, notify="success")
