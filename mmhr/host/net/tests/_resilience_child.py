from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import urllib.error

from base.host.boundary.untyped import object_of
from base.host.net.resilience import (
    Policy,
    agent_phase,
    jittered,
    retry,
)


def transports() -> dict[str, object]:
    import base.host.net

    assert base.host.net.__name__ == "base.host.net"
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": request.url.path})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert client.get("http://x.test/sync").json() == {"path": "/sync"}

    async def async_get() -> object:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return object_of((await client.get("http://x.test/async")).json)

    assert asyncio.run(async_get()) == {"path": "/async"}
    return {"transport_ok": True}


# meiva:note
# Phase mode goes through the door that promises not to draw, in a fresh process with a fixed
# identity, so the offset the test expects is the child's own.
def retry_phase() -> dict[str, object]:
    attempts = 0

    def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError("retry me")
        return "ok"

    span = 5.0
    waits: list[float] = []
    policy = Policy(max_attempts=2, jitter="phase", jitter_span=span)
    result = retry(policy, sleep=waits.append)(flaky)
    return {"result": result, "waits": waits, "phase": agent_phase(span)}


def main(case: str) -> dict[str, object]:
    if case == "transports":
        return transports()
    if case == "phase":
        return retry_phase()
    if case == "identity":
        return {
            "pid": os.getpid(),
            "phase": jittered(0, span=10, mode="phase", rng=random.SystemRandom()),
        }
    raise ValueError(f"unknown resilience test case: {case!r}")


if __name__ == "__main__":
    sys.stdout.write(json.dumps(main(sys.argv[1])))
