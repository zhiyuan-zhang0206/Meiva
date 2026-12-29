# meiva:note
# Binds the current SDK context to a stub host SDK listener for the length of a block: the SDK
# call under test dials a real Unix socket through its real transport, and the test scripts the
# host's answers and asserts the requests it received. `schedule=True` names the socket the way
# a host schedule process sees it.

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace

from meiva.sdk_surface.context.process import process_context
from meiva.support.tests.host_sdk.host_sdk_stub import HostSDKAnswer, HostSDKStub, host_sdk_stub


@contextmanager
def bound_host(answer: HostSDKAnswer, *, schedule: bool = False) -> Generator[HostSDKStub]:
    with host_sdk_stub(answer) as stub:
        bound = process_context.current_context()
        socket_env = stub.schedule_environ if schedule else stub.environ
        environ = {**(bound.environ or {}), **socket_env}
        process_context.bind_context(replace(bound, environ=environ))
        try:
            yield stub
        finally:
            process_context.bind_context(bound)
