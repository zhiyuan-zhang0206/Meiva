import logging

import pytest

from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    wait_for_antigravity_server,
)


async def test_closed_app_waits_at_the_legacy_cadence_until_it_reopens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reopened = AntigravityServer("127.0.0.1:4102", "fixture-reopened")
    sleeps: list[float] = []

    async def discover() -> AntigravityServer:
        if len(sleeps) < 2:
            raise RuntimeError("No app in fixture")
        return reopened

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    caplog.set_level(logging.INFO)
    assert await wait_for_antigravity_server(discover, sleep=sleep) == reopened
    assert sleeps == [30, 30]
    assert sum("waiting for the Antigravity app" in row.message for row in caplog.records) == 1
