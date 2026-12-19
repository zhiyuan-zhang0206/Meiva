from __future__ import annotations

import re
from pathlib import Path

import pytest

from base.sessions.pty import client, terminal_fence
from base.sessions.pty.tests.fence_error_service import fence_error_service
from ops.cluster_status import kill_agent_shells


@pytest.mark.parametrize(
    "error",
    [
        "fence failed",
        "unknown method 'kill'",
        "unknown method 'fence_agent_shells'",
        "unknown_method: fence_agent_shells",
    ],
)
def test_other_service_errors_propagate(unit_home: Path, error: str) -> None:
    with (
        fence_error_service(error) as calls,
        pytest.raises(client.ServiceError, match=re.escape(error)),
    ):
        kill_agent_shells(7, before_session_index=10, home=unit_home)
    assert calls == ["fence_agent_shells"]
    assert terminal_fence.read(unit_home).cutoffs == {7: 10}
