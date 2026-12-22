"""The input context a Host builds, for tests that drive an adapter."""

from __future__ import annotations

import httpx

from base.clock import Clock
from base.clock.tests.seeded_rng import seeded_rng
from meiva_meta_harness.agent_host.invocation.composer.input_context import InputContext
from meiva_meta_harness.agent_host.invocation.composer.recall import InputRecall
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites


def input_context(
    writes: HostLocalWrites, clock: Clock, decisions: httpx.AsyncBaseTransport | None = None
) -> InputContext:
    return InputContext(writes, clock, InputRecall(writes, seeded_rng(), decisions))
